"""Runtime settings, read once from the environment set by the OpenTofu module."""

import os
from dataclasses import dataclass
from enum import StrEnum

MAX_ROLLING_HOURS = 31 * 24


class Action(StrEnum):
    """What the kill switch does when the budget is reached."""

    DISABLE_BILLING = "DISABLE_BILLING"  # unlink the billing account (resources stop, data kept)
    SHUTDOWN = "SHUTDOWN"  # shut the project down (recoverable for 30 days)
    NONE = "NONE"  # alert only


@dataclass(frozen=True, slots=True)
class Settings:
    project_id: str
    action: Action
    monthly_budget: float
    currency: str
    # Anti-burst windows, each optional (None = off): month to date, as a % of
    # the monthly budget, and/or a fixed amount over the last N hours.
    anti_burst_monthly_percent: float | None = 100.0
    anti_burst_rolling_limit: float | None = None
    anti_burst_rolling_hours: float = 24.0
    firestore_database: str = "nobbomb"
    catalog_refresh_hours: float = 6.0
    budget_id: str = ""  # only notifications from this budget are trusted

    def __post_init__(self) -> None:
        if self.anti_burst_monthly_percent is None and self.anti_burst_rolling_limit is None:
            raise ValueError("enable at least one anti-burst window (monthly or rolling)")
        # Cloud Monitoring keeps the usage metrics for 6 weeks.
        if not 1 <= self.anti_burst_rolling_hours <= MAX_ROLLING_HOURS:
            raise ValueError(f"anti-burst rolling window must be 1 to {MAX_ROLLING_HOURS} hours")

    @property
    def anti_burst_monthly_limit(self) -> float | None:
        if self.anti_burst_monthly_percent is None:
            return None
        return self.monthly_budget * self.anti_burst_monthly_percent / 100

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        env = dict(os.environ) if env is None else env

        def required(name: str) -> str:
            value = env.get(name, "").strip()
            if not value:
                raise ValueError(f"missing environment variable {name}")
            return value

        def number(name: str, default: float | None = None) -> float:
            raw = env.get(name, "").strip()
            if not raw:
                if default is None:
                    raise ValueError(f"missing environment variable {name}")
                return default
            try:
                value = float(raw)
            except ValueError as err:
                raise ValueError(f"{name} must be a number, got {raw!r}") from err
            if value <= 0:
                raise ValueError(f"{name} must be > 0, got {value}")
            return value

        def optional(name: str, default: float | None) -> float | None:
            """Absent: default. Present but empty: off."""
            if name not in env:
                return default
            return number(name) if env[name].strip() else None

        action_raw = env.get("NOBBOMB_ACTION", Action.DISABLE_BILLING).strip().upper()
        try:
            action = Action(action_raw)
        except ValueError as err:
            allowed = ", ".join(a.value for a in Action)
            raise ValueError(
                f"NOBBOMB_ACTION must be one of {allowed}, got {action_raw!r}"
            ) from err

        return cls(
            project_id=required("NOBBOMB_PROJECT_ID"),
            action=action,
            monthly_budget=number("NOBBOMB_MONTHLY_BUDGET"),
            currency=required("NOBBOMB_CURRENCY").upper(),
            anti_burst_monthly_percent=optional("NOBBOMB_ANTI_BURST_MONTHLY_PERCENT", 100.0),
            anti_burst_rolling_limit=optional("NOBBOMB_ANTI_BURST_ROLLING_LIMIT", None),
            anti_burst_rolling_hours=number("NOBBOMB_ANTI_BURST_ROLLING_HOURS", 24.0),
            firestore_database=env.get("NOBBOMB_FIRESTORE_DATABASE", "").strip() or "nobbomb",
            catalog_refresh_hours=number("NOBBOMB_CATALOG_REFRESH_HOURS", 6.0),
            budget_id=env.get("NOBBOMB_BUDGET_ID", "").strip(),
        )
