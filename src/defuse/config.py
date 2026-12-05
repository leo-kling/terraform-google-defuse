"""Runtime settings, read once from the environment set by the OpenTofu module."""

import os
from collections.abc import Callable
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
    # Once a day, e-mail when a newer Defuse release is out (reads GitHub, sends nothing).
    update_check: bool = True
    firestore_database: str = "defuse"
    budget_id: str = ""  # only notifications from this budget are trusted
    # Guard settings that could not be read (their defaults are used instead).
    # Not raised here: a bad anti-burst setting must never stop the budget kill
    # switch, which reads the same configuration. The guard refuses to run.
    invalid: tuple[str, ...] = ()

    @property
    def anti_burst_monthly_limit(self) -> float | None:
        if self.anti_burst_monthly_percent is None:
            return None
        return self.monthly_budget * self.anti_burst_monthly_percent / 100

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        env = dict(os.environ) if env is None else env

        def text(name: str, default: str = "") -> str:
            return env.get(name, "").strip() or default

        def required(name: str) -> str:
            if not (value := text(name)):
                raise ValueError(f"missing environment variable {name}")
            return value

        def number(name: str, default: float | None = None) -> float:
            raw = text(name)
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
            raw = text(name).upper() or default.value
            try:
                return enum(raw)
            except ValueError as err:
                allowed = ", ".join(e.value for e in enum)
                raise ValueError(f"{name} must be one of {allowed}, got {raw!r}") from err

        invalid: list[str] = []

        def guard[T](read: Callable[[], T], default: T) -> T:
            try:
                return read()
            except ValueError as err:
                invalid.append(str(err))
                return default

        alert = GuardAction.ALERT
        whole_budget: float | None = 100.0
        return cls(
            project_id=required("DEFUSE_PROJECT_ID"),
            action=choice("DEFUSE_ACTION", Action, Action.DISABLE_BILLING),
            monthly_budget=number("DEFUSE_MONTHLY_BUDGET"),
            currency=required("DEFUSE_CURRENCY").upper(),
            anti_burst_monthly_percent=guard(
                lambda: optional("DEFUSE_ANTI_BURST_MONTHLY_PERCENT", 100.0), whole_budget
            ),
            anti_burst_rolling_limit=guard(
                lambda: optional("DEFUSE_ANTI_BURST_ROLLING_LIMIT", None), None
            ),
            anti_burst_rolling_hours=guard(
                lambda: number("DEFUSE_ANTI_BURST_ROLLING_HOURS", 24.0), 24.0
            ),
            api_calls_limit=guard(lambda: optional("DEFUSE_API_CALLS_LIMIT", None), None),
            api_calls_window_hours=guard(lambda: number("DEFUSE_API_CALLS_WINDOW_HOURS", 1.0), 1.0),
            api_calls_action=guard(
                lambda: choice("DEFUSE_API_CALLS_ACTION", GuardAction, alert), alert
            ),
            unpriced_action=guard(
                lambda: choice("DEFUSE_UNPRICED_ACTION", GuardAction, alert), alert
            ),
            update_check=text("DEFUSE_UPDATE_CHECK").lower() != "off",
            firestore_database=text("DEFUSE_FIRESTORE_DATABASE", "defuse"),
            budget_id=text("DEFUSE_BUDGET_ID"),
            invalid=tuple(invalid),
        )
