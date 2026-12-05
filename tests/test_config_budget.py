import base64
import json
from typing import Any

import pytest

from defuse.budget import InvalidNotificationError, parse
from defuse.config import Action, GuardAction, Settings

ENV = {
    "DEFUSE_PROJECT_ID": "my-project",
    "DEFUSE_MONTHLY_BUDGET": "50",
    "DEFUSE_CURRENCY": "eur",
}


def test_settings_defaults() -> None:
    settings = Settings.from_env(ENV)
    assert settings.project_id == "my-project"
    assert settings.action is Action.DISABLE_BILLING
    assert settings.currency == "EUR"
    assert settings.anti_burst_monthly_limit == 50
    assert settings.anti_burst_rolling_limit is None
    assert settings.firestore_database == "defuse"
    assert settings.api_calls_limit is None
    assert settings.api_calls_action is GuardAction.ALERT
    assert settings.unpriced_action is GuardAction.ALERT
    assert settings.invalid == ()


def test_settings_threshold() -> None:
    settings = Settings.from_env(
        {**ENV, "DEFUSE_ANTI_BURST_MONTHLY_PERCENT": "80", "DEFUSE_ACTION": "none"}
    )
    assert settings.anti_burst_monthly_limit == 40
    assert settings.action is Action.NONE


def test_settings_rolling_window_only() -> None:
    settings = Settings.from_env(
        {
            **ENV,
            "DEFUSE_ANTI_BURST_MONTHLY_PERCENT": "off",
            "DEFUSE_ANTI_BURST_ROLLING_LIMIT": "5",
            "DEFUSE_ANTI_BURST_ROLLING_HOURS": "48",
        }
    )
    assert settings.anti_burst_monthly_limit is None
    assert settings.anti_burst_rolling_limit == 5
    assert settings.anti_burst_rolling_hours == 48


def test_settings_api_call_guard() -> None:
    settings = Settings.from_env(
        {
            **ENV,
            "DEFUSE_API_CALLS_LIMIT": "100000",
            "DEFUSE_API_CALLS_WINDOW_HOURS": "6",
            "DEFUSE_API_CALLS_ACTION": "kill",
        }
    )
    assert settings.api_calls_limit == 100_000
    assert settings.api_calls_window_hours == 6
    assert settings.api_calls_action is GuardAction.KILL
    assert Settings.from_env({**ENV, "DEFUSE_API_CALLS_LIMIT": "off"}).api_calls_limit is None


def test_settings_unpriced_action() -> None:
    settings = Settings.from_env({**ENV, "DEFUSE_UNPRICED_ACTION": "kill"})
    assert settings.unpriced_action is GuardAction.KILL


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"DEFUSE_UNPRICED_ACTION": "PANIC"}, "DEFUSE_UNPRICED_ACTION must be one of ALERT, KILL"),
        ({"DEFUSE_API_CALLS_ACTION": "PANIC"}, "DEFUSE_API_CALLS_ACTION must be one of"),
        ({"DEFUSE_API_CALLS_LIMIT": "-1"}, "DEFUSE_API_CALLS_LIMIT must be > 0"),
        ({"DEFUSE_ANTI_BURST_ROLLING_HOURS": "0"}, "DEFUSE_ANTI_BURST_ROLLING_HOURS must be > 0"),
        ({"DEFUSE_ANTI_BURST_MONTHLY_PERCENT": "abc"}, "must be a number"),
    ],
)
def test_bad_guard_settings_are_kept_for_the_guard_not_raised(
    override: dict[str, str], message: str
) -> None:
    """A bad anti-burst setting must never stop the budget kill switch, which reads
    the same configuration: the guard refuses to run with them (AntiBurst._windows)."""
    settings = Settings.from_env({**ENV, **override})
    [problem] = settings.invalid
    assert message in problem
    assert Settings.from_env(ENV).invalid == ()


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"DEFUSE_PROJECT_ID": ""}, "DEFUSE_PROJECT_ID"),
        ({"DEFUSE_MONTHLY_BUDGET": "abc"}, "must be a number"),
        ({"DEFUSE_MONTHLY_BUDGET": "0"}, "must be > 0"),
        ({"DEFUSE_ACTION": "EXPLODE"}, "must be one of"),
    ],
)
def test_settings_rejects_bad_values(override: dict[str, str], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        Settings.from_env({**ENV, **override})


def test_settings_requires_budget() -> None:
    env = {k: v for k, v in ENV.items() if k != "DEFUSE_MONTHLY_BUDGET"}
    with pytest.raises(ValueError, match="missing environment variable DEFUSE_MONTHLY_BUDGET"):
        Settings.from_env(env)


def encode(payload: Any) -> str:
    return base64.b64encode(json.dumps(payload).encode()).decode()


def test_parse_notification() -> None:
    notification = parse(
        encode(
            {
                "budgetDisplayName": "defuse-my-project",
                "costAmount": 50.01,
                "budgetAmount": 50,
                "currencyCode": "EUR",
                "alertThresholdExceeded": 1.0,
            }
        )
    )
    assert notification.exceeded
    assert notification.currency == "EUR"


def test_parse_under_budget() -> None:
    assert not parse(encode({"costAmount": 10, "budgetAmount": 50})).exceeded


@pytest.mark.parametrize(
    "data",
    [
        "not base64!",
        base64.b64encode(b"not json").decode(),
        encode([1, 2]),
        encode({"budgetAmount": 50}),  # v1 crashed on this one (None < 50)
        encode({"costAmount": "12", "budgetAmount": 50}),
        encode({"costAmount": True, "budgetAmount": 50}),
        encode({"costAmount": 1, "budgetAmount": 0}),
    ],
)
def test_parse_rejects_invalid(data: str) -> None:
    with pytest.raises(InvalidNotificationError):
        parse(data)
