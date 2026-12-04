import base64
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

import main
from nobbomb.usage import billing_month_start
from tests.conftest import Logs

ENV = {
    "NOBBOMB_PROJECT_ID": "p",
    "NOBBOMB_MONTHLY_BUDGET": "10",
    "NOBBOMB_CURRENCY": "USD",
    "NOBBOMB_ACTION": "DISABLE_BILLING",
    "NOBBOMB_BUDGET_ID": "b-123",
}


@pytest.fixture
def triggered(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    reasons: list[str] = []

    class Recorder:
        def __init__(self, *_args: Any) -> None:
            pass

        def trigger(self, reason: str) -> str:
            reasons.append(reason)
            return "done"

    monkeypatch.setattr(main, "KillSwitch", Recorder)
    return reasons


def event(payload: Any, budget_id: str = "b-123") -> Any:
    data = base64.b64encode(json.dumps(payload).encode()).decode()
    attributes = {"schemaVersion": "1.0", "budgetId": budget_id}
    return SimpleNamespace(data={"message": {"data": data, "attributes": attributes}})


def test_kill_switch_fires_when_exceeded(triggered: list[str]) -> None:
    main.kill_switch(event({"costAmount": 10.5, "budgetAmount": 10, "currencyCode": "USD"}))
    assert triggered == ["cost 10.5 USD >= budget 10.0 USD"]


def test_kill_switch_fires_only_once_per_notification(triggered: list[str]) -> None:
    """v1 triggered the action twice per notification (core.py, then routes.py)."""
    main.kill_switch(event({"costAmount": 99, "budgetAmount": 10}))
    assert len(triggered) == 1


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
    assert triggered == []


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
    monkeypatch.setenv("NOBBOMB_ANTI_BURST_MONTHLY_PERCENT", "")
    monkeypatch.setenv("NOBBOMB_ANTI_BURST_ROLLING_LIMIT", "")
    main.kill_switch(event({"costAmount": 99, "budgetAmount": 10}))
    assert len(triggered) == 1


def test_kill_switch_rejects_other_budgets(triggered: list[str], logs: Logs) -> None:
    """Publishing a forged overrun on the topic must not be enough."""
    main.kill_switch(event({"costAmount": 99, "budgetAmount": 1}, budget_id="forged"))
    assert triggered == []
    assert "expected 'b-123'" in logs.errors[0]["message"]
