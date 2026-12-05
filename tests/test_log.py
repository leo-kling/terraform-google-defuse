import pytest

from defuse import log
from tests.conftest import Logs


def test_alert_outside_a_batch_is_sent_at_once(logs: Logs) -> None:
    log.alert("one")
    assert [a["message"] for a in logs.alerts] == ["one"]


def test_single_batched_alert_is_sent_unchanged(logs: Logs) -> None:
    with log.batched_alerts():
        log.alert("one", sku="A")
        assert logs.alerts == []
    assert [(a["message"], a["sku"], a["severity"]) for a in logs.alerts] == [
        ("one", "A", "WARNING")
    ]


def test_batched_alerts_become_one_line(logs: Logs) -> None:
    with log.batched_alerts():
        log.alert("one", sku="A")
        log.alert("two")
    [line] = logs.alerts
    assert line["message"] == "2 alerts: one | two"
    assert line["alerts"] == [{"message": "one", "sku": "A"}, {"message": "two"}]


def test_advice_comes_last_in_a_batch(logs: Logs) -> None:
    """The subject is cut at 255 bytes: what happened must come before advice."""
    with log.batched_alerts():
        log.alert("trend", advice=True)
        log.alert("limit reached")
        log.alert("new version", advice=True)
        log.alert("lost a role")
    [line] = logs.alerts
    assert line["message"] == "4 alerts: limit reached | lost a role | trend | new version"
    assert "advice" not in line["alerts"][0]


def test_critical_alert_is_never_held(logs: Logs) -> None:
    with log.batched_alerts():
        log.alert("killed", critical=True)
        assert [a["severity"] for a in logs.alerts] == ["CRITICAL"]
        log.alert("warn")
    assert [a["message"] for a in logs.alerts] == ["killed", "warn"]


def _crash_after_alert() -> None:
    with log.batched_alerts():
        log.alert("before the crash")
        raise RuntimeError


def test_held_alerts_are_sent_even_on_error(logs: Logs) -> None:
    with pytest.raises(RuntimeError):
        _crash_after_alert()
    assert [a["message"] for a in logs.alerts] == ["before the crash"]
    log.alert("after")  # the batch is closed
    assert len(logs.alerts) == 2


def test_no_alert_no_line(logs: Logs) -> None:
    with log.batched_alerts():
        log.info("routine")
    assert logs.alerts == []


def test_firestore_down_alerts_once_per_period_not_every_run(logs: Logs) -> None:
    """Fail open, but not every 5 minutes: Cloud Monitoring stops after 20 a day."""
    from datetime import UTC, datetime  # noqa: PLC0415

    from defuse.state import State  # noqa: PLC0415

    class Down:
        def get(self, _key: str) -> None:
            raise RuntimeError("firestore down")

    state = State(Down())  # type: ignore[arg-type]
    now = datetime(2026, 12, 15, tzinfo=UTC)
    assert [state.alert_once("k", now, "2026-12-15") for _ in range(3)] == [True, False, False]
    assert state.alert_once("k", now, "2026-12-16")
    assert state.alert_once("other", now, "2026-12-15")


# As logged by a real kill without its role (2026-12-05).
GRPC_403 = """403 User does not have permission on project to disable billing [reason: "IAM_PERMISSION_DENIED"
domain: "cloudbilling.googleapis.com"
metadata {
  key: "permission"
  value: "billing.resourceAssociations.delete"
}
, reason: "IAM_PERMISSION_DENIED"
domain: "cloudbilling.googleapis.com"
metadata {
  key: "permission"
  value: "resourcemanager.projects.deleteBillingAssignment"
}
]"""


def test_short_error_keeps_one_line_and_names_the_permissions() -> None:
    assert log.short_error(Exception(GRPC_403)) == (
        "403 User does not have permission on project to disable billing (missing"
        " billing.resourceAssociations.delete or resourcemanager.projects.deleteBillingAssignment)"
    )
    assert log.short_error(ValueError("bad value [x] in settings")) == "bad value [x] in settings"
    assert log.short_error(TimeoutError()) == "TimeoutError"
