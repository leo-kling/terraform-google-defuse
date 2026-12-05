"""Runtime settings, read once from the environment set by the OpenTofu module."""

import os
from dataclasses import dataclass
from enum import StrEnum


class Action(StrEnum):
    """What the kill switch does when the budget is reached."""

    DISABLE_BILLING = "DISABLE_BILLING"  # unlink the billing account (resources stop, data kept)
    SHUTDOWN = "SHUTDOWN"  # shut the project down (recoverable for 30 days)
    NONE = "NONE"  # alert only


class GuardAction(StrEnum):
    """What a guard does when it trips: too many API calls, or usage it cannot price."""

    ALERT = "ALERT"  # e-mail only
    KILL = "KILL"  # run the configured Action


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
    # API call guard (None = off): Google API requests made in the project over
    # the last N hours, whatever the service, priced or not.
    api_calls_limit: float | None = None
    api_calls_window_hours: float = 1.0
    api_calls_action: GuardAction = GuardAction.ALERT
    # Usage of a watched service that no catalog SKU matches (so not counted in
    # the estimate): e-mail once a month (ALERT), or run the action (KILL).
    unpriced_action: GuardAction = GuardAction.ALERT
    # Optional daily review of the usage by Gemini (advice only, never acts).
    ai_review: bool = False
    ai_review_model: str = "gemini-3.8-flash"
    # Once a day, e-mail when a newer Defuse release is out (reads GitHub, sends nothing).
    update_check: bool = True
    firestore_database: str = "defuse"
    catalog_refresh_hours: float = 6.0
    budget_id: str = ""  # only notifications from this budget are trusted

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
            """Absent: default. "off" (or empty): disabled."""
            if name not in env:
                return default
            return None if env[name].strip().lower() in {"", "off"} else number(name)

        def choice[E: StrEnum](name: str, enum: type[E], default: E) -> E:
            raw = env.get(name, "").strip().upper() or default.value
            try:
                return enum(raw)
            except ValueError as err:
                allowed = ", ".join(e.value for e in enum)
                raise ValueError(f"{name} must be one of {allowed}, got {raw!r}") from err

        return cls(
            project_id=required("DEFUSE_PROJECT_ID"),
            action=choice("DEFUSE_ACTION", Action, Action.DISABLE_BILLING),
            monthly_budget=number("DEFUSE_MONTHLY_BUDGET"),
            currency=required("DEFUSE_CURRENCY").upper(),
            anti_burst_monthly_percent=optional("DEFUSE_ANTI_BURST_MONTHLY_PERCENT", 100.0),
            anti_burst_rolling_limit=optional("DEFUSE_ANTI_BURST_ROLLING_LIMIT", None),
            anti_burst_rolling_hours=number("DEFUSE_ANTI_BURST_ROLLING_HOURS", 24.0),
            api_calls_limit=optional("DEFUSE_API_CALLS_LIMIT", None),
            api_calls_window_hours=number("DEFUSE_API_CALLS_WINDOW_HOURS", 1.0),
            api_calls_action=choice("DEFUSE_API_CALLS_ACTION", GuardAction, GuardAction.ALERT),
            unpriced_action=choice("DEFUSE_UNPRICED_ACTION", GuardAction, GuardAction.ALERT),
            ai_review=env.get("DEFUSE_AI_REVIEW", "").strip().lower() == "on",
            ai_review_model=env.get("DEFUSE_AI_REVIEW_MODEL", "").strip() or "gemini-3.8-flash",
            update_check=env.get("DEFUSE_UPDATE_CHECK", "").strip().lower() != "off",
            firestore_database=env.get("DEFUSE_FIRESTORE_DATABASE", "").strip() or "defuse",
            catalog_refresh_hours=number("DEFUSE_CATALOG_REFRESH_HOURS", 6.0),
            budget_id=env.get("DEFUSE_BUDGET_ID", "").strip(),
        )
