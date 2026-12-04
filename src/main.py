"""Cloud Run functions entry points (deployed by the OpenTofu module in tofu/)."""

from datetime import UTC, datetime
from typing import Any

import functions_framework

from defuse import budget, log
from defuse.anti_burst import AntiBurst
from defuse.config import Settings
from defuse.kill_switch import KillSwitch
from defuse.review import Reviewer, VertexGemini
from defuse.state import FirestoreStore, State
from defuse.usage import UsageReader, billing_month_start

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
            # Anyone allowed to publish on the topic could otherwise forge an overrun.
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
    start = notification.period_start
    if start and start < billing_month_start(datetime.now(UTC)):
        # Last month's totals (sent for a few days after the month ends, or a
        # late redelivery): cutting billing now would not undo that spend.
        log.info("Notification about a past billing month, ignored.")
        return
    if notification.exceeded:
        KillSwitch(settings.project_id, settings.action).trigger(
            f"cost {notification.cost} {notification.currency} "
            f">= budget {notification.budget} {notification.currency}"
        )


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
    if isinstance(body, dict) and body.get("task") == "review":
        if not settings.ai_review:
            log.warning("Gemini review requested but not enabled (ai_review_enabled).")
            return {"review": None, "error": "disabled"}, 200
        reviewer = Reviewer(
            settings=settings,
            guard=guard,
            usage=usage,
            state=state,
            gemini=VertexGemini(settings.project_id, settings.ai_review_model),
        )
        return reviewer.run(now), 200
    return guard.run(now), 200
