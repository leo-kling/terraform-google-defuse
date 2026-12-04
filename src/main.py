"""Cloud Run functions entry points (deployed by the OpenTofu module in tofu/)."""

from datetime import UTC, datetime
from typing import Any

import functions_framework

from nobbomb import budget, log
from nobbomb.anti_burst import AntiBurst
from nobbomb.config import Settings
from nobbomb.kill_switch import KillSwitch
from nobbomb.state import FirestoreStore, State
from nobbomb.usage import UsageReader, billing_month_start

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
def anti_burst(_request: Any) -> tuple[dict[str, Any], int]:
    """Called every 5 minutes by Cloud Scheduler (authenticated, never public)."""
    settings = Settings.from_env()
    guard = AntiBurst(
        settings=settings,
        state=State(FirestoreStore(settings.project_id, settings.firestore_database)),
        usage=UsageReader(settings.project_id),
        kill_switch=KillSwitch(settings.project_id, settings.action),
    )
    return guard.run(datetime.now(UTC)), 200
