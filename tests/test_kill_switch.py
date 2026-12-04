from types import SimpleNamespace
from typing import Any

import pytest
from google.api_core import exceptions
from google.cloud.resourcemanager_v3 import Project

from defuse.config import Action
from defuse.kill_switch import KillSwitch
from tests.conftest import Logs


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


def test_disable_billing_failure_propagates() -> None:
    """v1 swallowed this and returned 200, so Pub/Sub never retried."""

    class Broken(FakeBilling):
        def update_project_billing_info(self, *, name: str, project_billing_info: Any) -> Any:
            raise exceptions.PermissionDenied("missing role")

    with pytest.raises(exceptions.PermissionDenied):
        switch(Action.DISABLE_BILLING, billing=Broken()).trigger("t")


def test_kill_failure_is_a_critical_alert(logs: Logs) -> None:
    """Through the 5-minute CRITICAL policy, never hidden by an hourly routine alert."""

    class Broken(FakeBilling):
        def update_project_billing_info(self, *, name: str, project_billing_info: Any) -> Any:
            raise exceptions.PermissionDenied("missing role")

    with pytest.raises(exceptions.PermissionDenied):
        switch(Action.DISABLE_BILLING, billing=Broken()).trigger("t")
    [alert] = logs.alerts
    assert alert["severity"] == "CRITICAL"
    assert "Kill switch FAILED on" in alert["message"]
    assert "missing role" in alert["message"]


def test_shutdown_unlinks_billing_then_deletes() -> None:
    """A project pending deletion can keep incurring charges: unlink first."""
    billing, projects = FakeBilling(), FakeProjects()
    assert switch(Action.SHUTDOWN, billing, projects).trigger("t") == "shut_down"
    assert billing.updates == [("projects/p", "")]
    assert projects.deleted == ["projects/p"]


def test_shutdown_goes_on_when_unlink_fails(logs: Logs) -> None:
    class Broken(FakeBilling):
        def update_project_billing_info(self, *, name: str, project_billing_info: Any) -> Any:
            raise exceptions.PermissionDenied("missing role")

    projects = FakeProjects()
    assert switch(Action.SHUTDOWN, Broken(), projects).trigger("t") == "shut_down"
    assert projects.deleted == ["projects/p"]
    assert any("Cannot unlink billing" in e["message"] for e in logs.errors)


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
