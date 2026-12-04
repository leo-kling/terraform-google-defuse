"""Parsing of Cloud Billing budget notifications (Pub/Sub messages).

Format: https://cloud.google.com/billing/docs/how-to/budgets-programmatic-notifications
"""

import base64
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any


class InvalidNotificationError(ValueError):
    """The message is not a usable budget notification. Retrying will not fix it."""


@dataclass(frozen=True, slots=True)
class BudgetNotification:
    budget_name: str
    cost: float
    budget: float
    currency: str
    # Start of the budget period the amounts refer to. For the first days of a
    # month, Google keeps sending last month's totals.
    period_start: datetime | None = None

    @property
    def exceeded(self) -> bool:
        return self.cost >= self.budget


def _number(payload: dict[str, Any], key: str) -> float:
    value = payload.get(key)
    # bool is an int subclass: refuse it explicitly.
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise InvalidNotificationError(f"{key} is missing or not a number: {value!r}")
    return float(value)


def _datetime(payload: dict[str, Any], key: str) -> datetime | None:
    try:
        value = datetime.fromisoformat(str(payload[key]))
    except KeyError, ValueError:
        return None
    return value if value.tzinfo else None


def parse(message_data: str | bytes) -> BudgetNotification:
    """Decode the base64 `data` field of a Pub/Sub message."""
    try:
        payload = json.loads(base64.b64decode(message_data, validate=True))
    except ValueError as err:  # binascii.Error, UnicodeDecodeError, JSONDecodeError
        raise InvalidNotificationError(f"undecodable message data: {err}") from err
    if not isinstance(payload, dict):
        raise InvalidNotificationError("message data is not a JSON object")

    budget = _number(payload, "budgetAmount")
    if budget <= 0:
        raise InvalidNotificationError(f"budgetAmount must be > 0, got {budget}")
    return BudgetNotification(
        budget_name=str(payload.get("budgetDisplayName", "")),
        cost=_number(payload, "costAmount"),
        budget=budget,
        currency=str(payload.get("currencyCode", "")),
        period_start=_datetime(payload, "costIntervalStart"),
    )
