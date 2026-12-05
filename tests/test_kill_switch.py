from types import SimpleNamespace
from typing import Any

import pytest
from google.api_core import exceptions
from google.cloud.resourcemanager_v3 import Project

from defuse.config import Action
from defuse.kill_switch import KillSwitch
from defuse.state import State
from tests.conftest import Logs, MemoryStore
from tests.test_log import GRPC_403


class FakeBilling:
    def __init__(self, enabled: bool = True, readable: bool = True) -> None:
        self.enabled = enabled
        self.readable = readable
        self.updates: list[tuple[str, Any]] = []

    def get_project_billing_info(self, *, name: str) -> Any:
        if not self.readable:
            raise exceptions.PermissionDenied("nope")
        return SimpleNamespace(billing_enabled=self.enabled)

    def update_project_billing_info(self, *, name: str, project_billing_info: Any) -> Any:
        self.updates.append((name, project_billing_info.billing_account_name))
        self.enabled = False
        return project_billing_info


class FakeProjects:
    def __init__(self, error: Exception | None = None, state: str = "ACTIVE") -> None:
        self.error = error
        self.state = state
        self.deleted: list[str] = []

    def test_iam_permissions(self, *, request: dict[str, Any]) -> Any:
        granted = [p for p in request["permissions"] if p != "resourcemanager.projects.delete"]
        return SimpleNamespace(permissions=granted)

    def delete_project(self, *, name: str) -> Any:
        if self.error:
            raise self.error
        self.deleted.append(name)
        return object()

    def get_project(self, *, name: str) -> Any:
        return SimpleNamespace(state=getattr(Project.State, self.state))


def switch(action: Action, billing: Any = None, projects: Any = None) -> KillSwitch:
    return KillSwitch("p", action, billing=billing, projects=projects)


def test_disable_billing_unlinks_once(logs: Logs) -> None:
    billing = FakeBilling()
    ks = switch(Action.DISABLE_BILLING, billing=billing)
    assert ks.trigger("test") == "billing_disabled"
    assert billing.updates == [("projects/p", "")]
    # Budget notifications keep coming: the second one must be a no-op.
    assert ks.trigger("test") == "already_disabled"
    assert len(billing.updates) == 1
    assert len(logs.alerts) == 1


def test_disable_billing_without_read_permission() -> None:
    billing = FakeBilling(readable=False)
    assert switch(Action.DISABLE_BILLING, billing=billing).trigger("t") == "billing_disabled"
    assert billing.updates


class Broken(FakeBilling):
    """Billing cannot be unlinked."""

    def update_project_billing_info(self, *, name: str, project_billing_info: Any) -> Any:
        raise exceptions.PermissionDenied("missing role")


@pytest.mark.parametrize(
    "error",
    [
        exceptions.ServiceUnavailable("try later"),
        exceptions.NotFound("no billing info"),
        exceptions.InternalServerError("oops"),
    ],
)
def test_disable_billing_whatever_fails_when_reading(error: Exception) -> None:
    """Reading the billing state is an optimisation: a transient error must not delay the cut."""

    class Unreadable(FakeBilling):
        def get_project_billing_info(self, *, name: str) -> Any:
            raise error

    billing = Unreadable()
    assert switch(Action.DISABLE_BILLING, billing=billing).trigger("t") == "billing_disabled"
    assert billing.updates


def test_kill_failure_is_raised_and_a_critical_alert(logs: Logs) -> None:
    """Raised so Pub/Sub retries, and e-mailed through the CRITICAL policy."""
    with pytest.raises(exceptions.PermissionDenied):
        switch(Action.DISABLE_BILLING, billing=Broken()).trigger("t")
    [alert] = logs.alerts
    assert alert["severity"] == "CRITICAL"
    assert "Kill switch FAILED on" in alert["message"]
    assert "missing role" in alert["message"]
    assert "cut billing by hand" in alert["message"]


def test_kill_failure_e_mail_is_one_line_naming_the_permission(logs: Logs) -> None:
    """Seen on a real project: the gRPC details made a 12-line e-mail subject."""

    class NoRole(FakeBilling):
        def update_project_billing_info(self, *, name: str, project_billing_info: Any) -> Any:
            raise exceptions.PermissionDenied(GRPC_403.removeprefix("403 "))

    with pytest.raises(exceptions.PermissionDenied):
        switch(Action.DISABLE_BILLING, billing=NoRole()).trigger("t")
    [alert] = logs.alerts
    assert "\n" not in alert["message"]
    assert "(missing billing.resourceAssociations.delete or" in alert["message"]
    assert "Deploy Defuse again" in alert["message"]


def test_repeated_kill_failures_are_e_mailed_once_per_two_hours(
    store: MemoryStore, logs: Logs
) -> None:
    """Retries come every few minutes, and Cloud Monitoring stops after 20
    notifications a day per policy: the success e-mail must still get out."""
    ks = KillSwitch("p", Action.DISABLE_BILLING, billing=Broken(), state=State(store))  # type: ignore[arg-type]
    for _ in range(3):
        with pytest.raises(exceptions.PermissionDenied):
            ks.trigger("t")
    assert len(logs.alerts) == 1
    assert sum("still failing" in e["message"] for e in logs.entries) == 2


def test_shutdown_unlinks_billing_then_deletes() -> None:
    """A project pending deletion can keep incurring charges: unlink first."""
    billing, projects = FakeBilling(), FakeProjects()
    assert switch(Action.SHUTDOWN, billing, projects).trigger("t") == "shut_down"
    assert billing.updates == [("projects/p", "")]
    assert projects.deleted == ["projects/p"]


def test_shutdown_goes_on_when_unlink_fails(logs: Logs) -> None:
    projects = FakeProjects()
    assert switch(Action.SHUTDOWN, Broken(), projects).trigger("t") == "shut_down"
    assert projects.deleted == ["projects/p"]
    assert any("Cannot unlink billing" in e["message"] for e in logs.errors)
    # The e-mail must not claim billing is cut.
    [alert] = logs.alerts
    assert alert["message"].startswith("Billing could NOT be unlinked")


def test_shutdown_alert_says_billing_is_unlinked(logs: Logs) -> None:
    switch(Action.SHUTDOWN, FakeBilling(), FakeProjects()).trigger("t")
    [alert] = logs.alerts
    assert alert["message"].startswith("Billing unlinked and project p shut down")


def test_shutdown_is_idempotent() -> None:
    projects = FakeProjects(
        error=exceptions.FailedPrecondition("already pending deletion"), state="DELETE_REQUESTED"
    )
    result = switch(Action.SHUTDOWN, FakeBilling(enabled=False), projects).trigger("t")
    assert result == "already_shut_down"


def test_shutdown_blocked_is_not_mistaken_for_done() -> None:
    """FailedPrecondition also means "cannot delete" (e.g. Cloud Endpoints services left)."""
    projects = FakeProjects(error=exceptions.FailedPrecondition("active child resource"))
    with pytest.raises(exceptions.FailedPrecondition):
        switch(Action.SHUTDOWN, FakeBilling(), projects).trigger("t")


def test_failed_deletion_says_billing_is_already_cut(logs: Logs) -> None:
    projects = FakeProjects(error=exceptions.FailedPrecondition("active child resource"))
    with pytest.raises(exceptions.FailedPrecondition):
        switch(Action.SHUTDOWN, FakeBilling(), projects).trigger("t")
    [alert] = logs.alerts
    assert "Billing is unlinked, but the project is NOT deleted" in alert["message"]


def test_none_only_alerts(logs: Logs) -> None:
    assert switch(Action.NONE).trigger("t") == "none"
    assert len(logs.alerts) == 1


def test_missing_permissions_per_action() -> None:
    projects = FakeProjects()  # grants everything but project deletion
    assert switch(Action.DISABLE_BILLING, projects=projects).missing_permissions() == []
    assert switch(Action.SHUTDOWN, projects=projects).missing_permissions() == [
        "resourcemanager.projects.delete"
    ]
    assert switch(Action.NONE).missing_permissions() == []
