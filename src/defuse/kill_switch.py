"""The kill switch itself: cut billing, shut the project down, or only alert.

Every action is idempotent, because budget notifications keep arriving after
the budget is exceeded and Pub/Sub redelivers failed messages. Errors are
raised, not swallowed, so the caller fails and Pub/Sub retries.
"""

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from google.api_core import exceptions

from defuse import log
from defuse.config import Action
from defuse.state import State

if TYPE_CHECKING:
    from google.cloud.billing_v1 import CloudBillingClient
    from google.cloud.resourcemanager_v3 import ProjectsClient


# What each action needs on the project (granted by the OpenTofu module).
UNLINK = "resourcemanager.projects.deleteBillingAssignment"
REQUIRED_PERMISSIONS = {
    Action.DISABLE_BILLING: (UNLINK,),
    Action.SHUTDOWN: (UNLINK, "resourcemanager.projects.delete"),
    Action.NONE: (),
}


class KillSwitch:
    def __init__(
        self,
        project_id: str,
        action: Action,
        billing: CloudBillingClient | None = None,
        projects: ProjectsClient | None = None,
        state: State | None = None,
    ) -> None:
        self.project_id = project_id
        self.action = action
        self._name = f"projects/{project_id}"
        self._billing = billing
        self._projects = projects
        self._state = state
        self._unlinked = False  # this run cut billing (or found it already cut)

    def trigger(self, reason: str) -> str:
        """Run the configured action. Returns what was done, for logs and tests."""
        log.warning(f"Kill switch triggered ({self.action}): {reason}", reason=reason)
        self._unlinked = False
        try:
            match self.action:
                case Action.DISABLE_BILLING:
                    return self._disable_billing(reason)
                case Action.SHUTDOWN:
                    return self._shutdown(reason)
                case Action.NONE:
                    log.alert(
                        f"Limit reached on {self.project_id}, nothing cut (action NONE): {reason}"
                    )
                    return "none"
        except Exception as err:
            consequence = (
                "Billing is unlinked, but the project is NOT deleted: delete it by hand."
                if self._unlinked
                else "Spend may continue: cut billing by hand."
            )
            detail = log.short_error(err)
            message = f"Kill switch FAILED on {self.project_id} ({self.action}): {detail}. "
            if "(missing " in detail:
                message += (
                    "Deploy Defuse again (`mise run deploy` or `tofu apply`) to restore its roles. "
                )
            if self._first_failure_alert():
                log.alert(message + consequence, critical=True, reason=reason)
            else:
                log.warning(message + "Already e-mailed, still failing.", reason=reason)
            raise

    def _first_failure_alert(self) -> bool:
        """A failing kill is retried every few minutes: e-mail it once every 2 hours.

        Cloud Monitoring stops notifying after 20 notifications a day per policy:
        an e-mail per retry would use them in under 2 hours, and the e-mail saying
        the kill finally worked would then be lost.
        """
        if self._state is None:
            return True
        now = datetime.now(UTC)
        return self._state.alert_once("kill_failed", now, f"{now:%Y-%m-%d}T{now.hour // 2 * 2:02d}")

    def missing_permissions(self) -> list[str]:
        """Permissions the action needs but no longer has: found now, not when it fires."""
        needed = REQUIRED_PERMISSIONS[self.action]
        if not needed:
            return []
        projects = self._projects or _projects_client()
        granted = set(
            projects.test_iam_permissions(
                request={"resource": self._name, "permissions": list(needed)}
            ).permissions
        )
        return [p for p in needed if p not in granted]

    def _disable_billing(self, reason: str) -> str:
        if not self._unlink_billing():
            return "already_disabled"
        log.alert(f"Billing disabled on {self.project_id}: {reason}", critical=True)
        return "billing_disabled"

    def _unlink_billing(self) -> bool:
        """Unlink the billing account. False if it was already unlinked."""
        billing = self._billing or _billing_client()
        try:
            enabled = billing.get_project_billing_info(name=self._name).billing_enabled
        except Exception as err:
            # Reading is only an optimisation: whatever fails, try to unlink anyway.
            log.warning(f"Cannot read billing info ({err}), unlinking anyway.")
            enabled = True
        if not enabled:
            log.info("Billing already disabled, nothing to do.")
            self._unlinked = True
            return False
        from google.cloud.billing_v1 import ProjectBillingInfo  # noqa: PLC0415

        # An empty billing account name unlinks the project from its billing account.
        billing.update_project_billing_info(
            name=self._name, project_billing_info=ProjectBillingInfo(billing_account_name="")
        )
        self._unlinked = True
        return True

    def _shutdown(self, reason: str) -> str:
        # Google advises unlinking billing first: a project pending deletion can
        # keep incurring charges until the end of the billing cycle.
        try:
            self._unlink_billing()
        except Exception:
            log.error("Cannot unlink billing before shutdown, shutting down anyway.", exc_info=True)

        projects = self._projects or _projects_client()
        try:
            # Do not wait for the long-running operation: this function is
            # about to be shut down with the rest of the project.
            projects.delete_project(name=self._name)
        except exceptions.FailedPrecondition:
            # Also raised when deletion is blocked (e.g. a Cloud Endpoints
            # service still exists): only "already pending" is fine.
            from google.cloud.resourcemanager_v3 import Project  # noqa: PLC0415

            if projects.get_project(name=self._name).state != Project.State.DELETE_REQUESTED:
                raise
            log.info("Project already pending deletion, nothing to do.")
            return "already_shut_down"
        billing = (
            "Billing unlinked and project"
            if self._unlinked
            else "Billing could NOT be unlinked (charges may continue until deletion); project"
        )
        log.alert(
            f"{billing} {self.project_id} shut down (recoverable for 30 days): {reason}",
            critical=True,
        )
        return "shut_down"


def _billing_client() -> CloudBillingClient:
    from google.cloud import billing_v1  # noqa: PLC0415 - keep cold starts light

    return billing_v1.CloudBillingClient()


def _projects_client() -> ProjectsClient:
    from google.cloud import resourcemanager_v3  # noqa: PLC0415

    return resourcemanager_v3.ProjectsClient()
