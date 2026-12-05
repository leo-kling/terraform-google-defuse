"""Cloud Run functions entry points (deployed by the OpenTofu module at the repository root)."""

from datetime import UTC, datetime, timedelta
from typing import Any

import functions_framework

from defuse import budget, log
from defuse.anti_burst import AntiBurst
from defuse.config import Action, Settings
from defuse.kill_switch import KillSwitch
from defuse.review import Reviewer, VertexGemini
from defuse.state import FirestoreStore, State
from defuse.update import check_for_update
from defuse.usage import BILLING_TZ, UsageReader, billing_month_start

log.setup()


@functions_framework.cloud_event
def kill_switch(cloud_event: Any) -> None:
    """Budget notification from Pub/Sub. Raising makes Pub/Sub retry."""
    settings = Settings.from_env()
    try:
        message = cloud_event.data["message"]
        notification = budget.parse(message["data"])
        sender = (message.get("attributes") or {}).get("budgetId", "")
        if settings.budget_id and sender != settings.budget_id:
            # Only our budget counts. A guard against mistakes, not forgery: whoever
            # can publish on the topic can also set this attribute.
            raise budget.InvalidNotificationError(
                f"message from budget {sender!r}, expected {settings.budget_id!r}"
            )
    except (budget.InvalidNotificationError, KeyError, TypeError, AttributeError) as err:
        # A malformed message will never parse: log it (e-mailed) and ack it.
        log.error(f"Ignoring invalid budget notification: {err}")
        return

    log.info(
        f"Budget notification: {notification.cost} / {notification.budget} {notification.currency}",
        budget=notification.budget_name,
        period_start=notification.period_start.isoformat() if notification.period_start else None,
    )
    amounts = (
        f"cost {notification.cost} {notification.currency} "
        f">= budget {notification.budget} {notification.currency}"
    )
    month_start = billing_month_start(datetime.now(UTC))
    start = notification.period_start
    # A day of margin, so that this month's notifications are never taken for
    # last month's, whatever time zone Google writes the period start in.
    if start and start < month_start - timedelta(days=1):
        # Last month's totals (sent for a few days after the month ends, or a
        # late redelivery): cutting billing now would not undo that spend.
        period = f"{start.astimezone(BILLING_TZ):%Y-%m}"
        if notification.exceeded and first_alert(settings, "budget_past", period):
            log.alert(
                f"Last month's budget was exceeded on {settings.project_id} ({amounts}). Defuse"
                " does not act on a closed month: check that nothing is still running."
            )
        else:
            log.info("Notification about a past billing month, ignored.")
        return
    if notification.exceeded:
        if settings.action is Action.NONE and not first_alert(
            settings, "budget", f"{month_start:%Y-%m}"
        ):
            # Google keeps notifying several times a day: one e-mail a month is enough.
            log.info("Budget exceeded, already alerted this month.")
            return
        KillSwitch(settings.project_id, settings.action).trigger(amounts)


def first_alert(settings: Settings, key: str, period: str) -> bool:
    """True the first time `key` is seen in `period`. Fails open: two e-mails beat none."""
    try:
        state = State(FirestoreStore(settings.project_id, settings.firestore_database))
    except Exception:
        log.error("Cannot read alert history from Firestore, alerting anyway.", exc_info=True)
        return True
    return state.alert_once(key, datetime.now(UTC), period)


@functions_framework.http
def anti_burst(request: Any) -> tuple[dict[str, Any], int]:
    """Called by Cloud Scheduler (authenticated, never public): every 5 minutes
    for the guard, and once a day with {"task": "review"} for the Gemini review."""
    settings = Settings.from_env()
    state = State(FirestoreStore(settings.project_id, settings.firestore_database))
    usage = UsageReader(settings.project_id)
    guard = AntiBurst(
        settings=settings,
        state=state,
        usage=usage,
        kill_switch=KillSwitch(settings.project_id, settings.action),
    )
    now = datetime.now(UTC)
    body = request.get_json(silent=True) if request is not None else None
    with log.batched_alerts():
        return _anti_burst(
            settings=settings, state=state, usage=usage, guard=guard, body=body, now=now
        )


def _anti_burst(
    *,
    settings: Settings,
    state: State,
    usage: UsageReader,
    guard: AntiBurst,
    body: Any,
    now: datetime,
) -> tuple[dict[str, Any], int]:
    if isinstance(body, dict) and body.get("task") == "review":
        if not settings.ai_review:
            log.warning("Gemini review requested but not enabled (ai_review_enabled).")
            return {"review": None, "error": "disabled"}, 200
        reviewer = Reviewer(
            settings=settings,
            catalog=guard.catalog,
            usage=usage,
            state=state,
            gemini=VertexGemini(settings.project_id, settings.ai_review_model),
        )
        return reviewer.run(now), 200
    report = guard.run(now)
    if settings.update_check:
        report["newer_release"] = check_for_update(settings.project_id, state, now)
    return report, 200
