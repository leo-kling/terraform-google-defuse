import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

import main
from defuse.usage import billing_month_start
from tests.conftest import Logs, MemoryStore

ENV = {
    "DEFUSE_PROJECT_ID": "p",
    "DEFUSE_MONTHLY_BUDGET": "10",
    "DEFUSE_CURRENCY": "USD",
    "DEFUSE_ACTION": "DISABLE_BILLING",
    "DEFUSE_BUDGET_ID": "b-123",
}


@pytest.fixture
def triggered(monkeypatch: pytest.MonkeyPatch, store: MemoryStore) -> list[str]:
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    reasons: list[str] = []

    class Recorder:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def trigger(self, reason: str) -> str:
            reasons.append(reason)
            return "done"

    monkeypatch.setattr(main, "KillSwitch", Recorder)
    monkeypatch.setattr(main, "FirestoreStore", lambda *_args: store)  # no Firestore in tests
    return reasons


def event(payload: Any, budget_id: str = "b-123") -> Any:
    data = base64.b64encode(json.dumps(payload).encode()).decode()
    attributes = {"schemaVersion": "1.0", "budgetId": budget_id}
    return SimpleNamespace(data={"message": {"data": data, "attributes": attributes}})


def test_kill_switch_fires_when_exceeded(triggered: list[str]) -> None:
    main.kill_switch(event({"costAmount": 10.5, "budgetAmount": 10, "currencyCode": "USD"}))
    assert triggered == ["cost 10.5 USD >= budget 10.0 USD"]


def test_kill_switch_ignores_under_budget(triggered: list[str]) -> None:
    main.kill_switch(event({"costAmount": 9.99, "budgetAmount": 10}))
    assert triggered == []


@pytest.mark.parametrize("data", [{}, {"message": {}}, None, {"message": {"data": "%%%"}}])
def test_kill_switch_acks_malformed_messages(triggered: list[str], logs: Logs, data: Any) -> None:
    main.kill_switch(SimpleNamespace(data=data))  # type: ignore[arg-type]
    assert triggered == []
    assert logs.errors


def test_kill_switch_ignores_last_month(triggered: list[str], logs: Logs) -> None:
    """Google keeps sending last month's totals for a few days into the new month."""
    payload = {"costAmount": 99, "budgetAmount": 10, "costIntervalStart": "2020-01-01T08:00:00Z"}
    main.kill_switch(event(payload))
    main.kill_switch(event(payload))
    assert triggered == []
    # An exceeded closed month is still worth one e-mail: something may keep running.
    [alert] = logs.alerts
    assert alert["message"].startswith("Last month's budget was exceeded on p")


def test_kill_switch_month_boundary_has_a_margin(triggered: list[str]) -> None:
    """A period start written as UTC midnight (still last month in California) is this month."""
    start = billing_month_start(datetime.now(UTC)).astimezone(UTC) - timedelta(hours=8)
    payload = {
        "costAmount": 99,
        "budgetAmount": 10,
        "costIntervalStart": f"{start:%Y-%m-%dT%H:%M:%SZ}",
    }
    main.kill_switch(event(payload))
    assert len(triggered) == 1


def test_kill_switch_with_none_alerts_once_a_month(
    triggered: list[str], monkeypatch: pytest.MonkeyPatch, logs: Logs
) -> None:
    monkeypatch.setenv("DEFUSE_ACTION", "NONE")
    for _ in range(3):
        main.kill_switch(event({"costAmount": 99, "budgetAmount": 10}))
    assert len(triggered) == 1
    assert any("already alerted this month" in e["message"] for e in logs.entries)


def test_kill_switch_current_month(triggered: list[str]) -> None:
    start = billing_month_start(datetime.now(UTC)).astimezone(UTC)
    payload = {
        "costAmount": 99,
        "budgetAmount": 10,
        "costIntervalStart": f"{start:%Y-%m-%dT%H:%M:%SZ}",
    }
    main.kill_switch(event(payload))
    assert len(triggered) == 1


def test_kill_switch_survives_anti_burst_settings(
    triggered: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both anti-burst windows off (anti-burst disabled) must not break the kill switch."""
    monkeypatch.setenv("DEFUSE_ANTI_BURST_MONTHLY_PERCENT", "")
    monkeypatch.setenv("DEFUSE_ANTI_BURST_ROLLING_LIMIT", "")
    main.kill_switch(event({"costAmount": 99, "budgetAmount": 10}))
    assert len(triggered) == 1


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("DEFUSE_ANTI_BURST_ROLLING_HOURS", "0"),
        ("DEFUSE_ANTI_BURST_MONTHLY_PERCENT", "abc"),
        ("DEFUSE_API_CALLS_LIMIT", "-5"),
        ("DEFUSE_API_CALLS_ACTION", "PANIC"),
        ("DEFUSE_UNPRICED_ACTION", "kil"),
    ],
)
def test_kill_switch_survives_a_bad_guard_setting(
    triggered: list[str], monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    """A bad anti-burst setting must never stop the budget kill switch."""
    monkeypatch.setenv(name, value)
    main.kill_switch(event({"costAmount": 99, "budgetAmount": 10}))
    assert len(triggered) == 1


def test_kill_switch_alerts_even_when_firestore_is_down(
    triggered: list[str], monkeypatch: pytest.MonkeyPatch, logs: Logs
) -> None:
    """The alert history fails open: with NONE, two e-mails beat none."""

    class Down:
        def get(self, _key: str) -> Any:
            raise RuntimeError("firestore down")

    monkeypatch.setenv("DEFUSE_ACTION", "NONE")
    monkeypatch.setattr(main, "FirestoreStore", lambda *_args: Down())
    main.kill_switch(event({"costAmount": 99, "budgetAmount": 10}))
    assert len(triggered) == 1
    assert any("alerting anyway" in e["message"] for e in logs.errors)


def test_kill_switch_failure_is_logged_with_its_cause_then_raised(
    triggered: list[str], monkeypatch: pytest.MonkeyPatch, logs: Logs
) -> None:
    """Raised so Pub/Sub retries; logged first so the error e-mail says what failed."""

    class Failing:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def trigger(self, _reason: str) -> str:
            raise RuntimeError("billing API down")

    monkeypatch.setattr(main, "KillSwitch", Failing)
    with pytest.raises(RuntimeError):
        main.kill_switch(event({"costAmount": 99, "budgetAmount": 10}))
    assert logs.errors[-1]["message"] == "Kill switch run failed: billing API down"


def test_kill_switch_rejects_other_budgets(triggered: list[str], logs: Logs) -> None:
    """Publishing a forged overrun on the topic must not be enough."""
    main.kill_switch(event({"costAmount": 99, "budgetAmount": 1}, budget_id="forged"))
    assert triggered == []
    assert "expected 'b-123'" in logs.errors[0]["message"]


# The functions_framework decorator types the entry point for Flask requests.
anti_burst: Any = main.anti_burst


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch, triggered: list[str]) -> list[str]:
    """What the anti_burst entry point ran: 'guard', 'update'."""
    calls: list[str] = []

    class Stub:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

    class Guard(Stub):
        def run(self, _now: datetime) -> dict[str, Any]:
            calls.append("guard")
            return {}

    monkeypatch.setattr(main, "UsageReader", Stub)
    monkeypatch.setattr(main, "AntiBurst", Guard)
    # Never reach GitHub from tests.
    monkeypatch.setattr(main, "check_for_update", lambda *_a, **_k: calls.append("update"))
    return calls


def test_anti_burst_runs_the_guard_then_the_update_check(ran: list[str]) -> None:
    assert anti_burst(None)[1] == 200
    assert ran == ["guard", "update"]


def test_anti_burst_update_check_can_be_turned_off(
    ran: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEFUSE_UPDATE_CHECK", "off")
    anti_burst(None)
    assert ran == ["guard"]


def test_anti_burst_failure_is_logged_with_its_cause_then_raised(
    ran: list[str], monkeypatch: pytest.MonkeyPatch, logs: Logs
) -> None:
    monkeypatch.setenv("DEFUSE_CURRENCY", "")
    with pytest.raises(ValueError, match="DEFUSE_CURRENCY"):
        anti_burst(None)
    assert logs.errors[-1]["message"].startswith("Anti-burst run failed: missing environment")
    assert ran == []
