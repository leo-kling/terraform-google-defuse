import base64
import json
from typing import Any

import pytest

from nobbomb.budget import InvalidNotificationError, parse
from nobbomb.config import Action, Settings

ENV = {
    "NOBBOMB_PROJECT_ID": "my-project",
    "NOBBOMB_MONTHLY_BUDGET": "50",
    "NOBBOMB_CURRENCY": "eur",
}


def test_settings_defaults() -> None:
    settings = Settings.from_env(ENV)
    assert settings.project_id == "my-project"
    assert settings.action is Action.DISABLE_BILLING
    assert settings.currency == "EUR"
    assert settings.anti_burst_monthly_limit == 50
    assert settings.anti_burst_rolling_limit is None
    assert settings.firestore_database == "nobbomb"


def test_settings_threshold() -> None:
    settings = Settings.from_env(
        {**ENV, "NOBBOMB_ANTI_BURST_MONTHLY_PERCENT": "80", "NOBBOMB_ACTION": "none"}
    )
    assert settings.anti_burst_monthly_limit == 40
    assert settings.action is Action.NONE


def test_settings_rolling_window_only() -> None:
    settings = Settings.from_env(
        {
            **ENV,
            "NOBBOMB_ANTI_BURST_MONTHLY_PERCENT": "",
            "NOBBOMB_ANTI_BURST_ROLLING_LIMIT": "5",
            "NOBBOMB_ANTI_BURST_ROLLING_HOURS": "48",
        }
    )
    assert settings.anti_burst_monthly_limit is None
    assert settings.anti_burst_rolling_limit == 5
    assert settings.anti_burst_rolling_hours == 48


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"NOBBOMB_PROJECT_ID": ""}, "NOBBOMB_PROJECT_ID"),
        ({"NOBBOMB_MONTHLY_BUDGET": "abc"}, "must be a number"),
        ({"NOBBOMB_MONTHLY_BUDGET": "0"}, "must be > 0"),
        ({"NOBBOMB_ACTION": "EXPLODE"}, "must be one of"),
        ({"NOBBOMB_ANTI_BURST_MONTHLY_PERCENT": ""}, "at least one anti-burst window"),
        (
            {"NOBBOMB_ANTI_BURST_ROLLING_LIMIT": "5", "NOBBOMB_ANTI_BURST_ROLLING_HOURS": "1000"},
            "1 to 744 hours",
        ),
    ],
)
def test_settings_rejects_bad_values(override: dict[str, str], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        Settings.from_env({**ENV, **override})


def test_settings_requires_budget() -> None:
    env = {k: v for k, v in ENV.items() if k != "NOBBOMB_MONTHLY_BUDGET"}
    with pytest.raises(ValueError, match="missing environment variable NOBBOMB_MONTHLY_BUDGET"):
        Settings.from_env(env)


def encode(payload: Any) -> str:
    return base64.b64encode(json.dumps(payload).encode()).decode()


def test_parse_notification() -> None:
    notification = parse(
        encode(
            {
                "budgetDisplayName": "nobbomb-my-project",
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
