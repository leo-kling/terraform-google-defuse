"""Self-checks: is Defuse itself still able to protect the project?

- Permissions: a revoked role would only show when the kill switch fires, so
  every run asks IAM whether the service account can still act.
- Blindness: Defuse reads Firestore and calls Google APIs on every run, so over
  an hour both metrics must show at least its own usage. If one shows nothing
  for an hour of runs, a metric was renamed or a role lost: Defuse says so
  instead of estimating 0 and looking healthy.

Self-checks only alert: they never cut billing.
"""

from collections.abc import Sequence
from datetime import datetime, timedelta

from defuse import log
from defuse.config import Settings
from defuse.families import Family
from defuse.kill_switch import KillSwitch
from defuse.state import State
from defuse.usage import UsageReader, billing_day

# Every run reads Firestore (at least the price cache): this family must see it.
CANARY_FAMILY = "firestore_reads"
# How long a self-check must see nothing before alerting: covers a fresh deploy,
# a paused guard that resumes, and the few minutes metrics take to arrive.
BLIND_AFTER = timedelta(hours=1)


class Health:
    def __init__(
        self,
        *,
        settings: Settings,
        state: State,
        usage: UsageReader,
        kill_switch: KillSwitch,
        families: Sequence[Family],
    ) -> None:
        self.settings = settings
        self.state = state
        self.usage = usage
        self.kill_switch = kill_switch
        self.families = families

    def check_permissions(self, now: datetime) -> None:
        """A revoked role would only show when the kill switch fires: check every run."""
        try:
            missing = self.kill_switch.missing_permissions()
        except Exception:
            log.warning("Cannot check Defuse's permissions.", exc_info=True)
            return
        if missing and self.state.alert_once("permissions", now, billing_day(now)):
            s = self.settings
            log.alert(
                f"Defuse could not {s.action} {s.project_id} right now: its service account lacks"
                f" {', '.join(missing)}. Deploy Defuse again (`mise run deploy` or"
                " `tofu apply`) to restore its roles.",
                missing=missing,
            )

    def canary(self, now: datetime) -> None:
        """Firestore reads over the last hour: at least Defuse's own, or it is blind."""
        family = next((f for f in self.families if f.name == CANARY_FAMILY), None)
        if family is None:
            return
        try:
            reads = sum(s.total for s in self.usage.between(family, now - BLIND_AFTER, now))
        except Exception:
            log.error("Cannot read the Firestore canary from Cloud Monitoring.", exc_info=True)
            return
        self.watch_blind(
            CANARY_FAMILY,
            seen=reads,
            now=now,
            what="Cloud Monitoring shows no Firestore read in the last hour, not even Defuse's"
            " own: usage is not reaching Defuse, so the cost estimate is blind (it reads 0).",
        )

    def watch_blind(self, check: str, *, seen: float, now: datetime, what: str) -> None:
        """Alert (once a day) when `check` has seen no usage at all for BLIND_AFTER."""
        try:
            since = self.state.blind_since(check)
            if seen > 0:
                if since is not None:
                    self.state.set_blind(check, None)
                return
            if since is None:
                self.state.set_blind(check, now)
                return
        except Exception:
            log.error("Cannot read the self-check state from Firestore.", exc_info=True)
            return
        if now - since < BLIND_AFTER:
            return
        if self.state.alert_once(f"blind:{check}", now, billing_day(now)):
            log.alert(
                f"Defuse is blind on {self.settings.project_id}: {what} A metric may have been"
                " renamed, or the service account lost roles/monitoring.viewer. Check the"
                " Defuse logs, and update Defuse.",
                check=check,
                blind_since=since.isoformat(),
            )
