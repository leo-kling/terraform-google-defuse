"""Once a day, tell the user when a newer Defuse release is out.

It only reads the latest release number from GitHub: nothing is sent, nothing
is installed. Updating stays the user's choice (`mise run update`, or the
module version in their own OpenTofu/Terraform code).
"""

import re
import urllib.request
from collections.abc import Callable
from datetime import datetime
from urllib.error import HTTPError

from defuse import __version__, log
from defuse.state import State
from defuse.usage import billing_day

REPOSITORY = "https://github.com/leo-kling/terraform-google-defuse"
# Redirects to .../releases/tag/vX.Y.Z. Not the GitHub API: its limit of 60
# requests an hour is per IP, and Cloud Run shares its outgoing IPs.
LATEST = f"{REPOSITORY}/releases/latest"
VERSION = re.compile(r"/tag/v?(\d+)\.(\d+)\.(\d+)$")
REMIND_DAYS = 30

Fetch = Callable[[str], str | None]  # URL -> where it redirects (None: no redirect)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        return None  # urllib then raises HTTPError, whose headers hold the Location


def fetch_redirect(url: str) -> str | None:
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        opener.open(urllib.request.Request(url, method="HEAD"), timeout=5)
    except HTTPError as err:
        if 300 <= err.code < 400:
            return err.headers.get("Location")
        raise
    return None


def parse_version(text: str) -> tuple[int, int, int] | None:
    match = VERSION.search(text)
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def check_for_update(
    project_id: str,
    state: State,
    now: datetime,
    *,
    current: str = __version__,
    fetch: Fetch = fetch_redirect,
) -> str | None:
    """The newer version, if any (alerted once, then every REMIND_DAYS). Never raises."""
    try:
        # Asked once a day only: the first run of the day does it.
        if not state.should_alert("update_check", now, billing_day(now)):
            return None
        location = fetch(LATEST) or ""
    except Exception as err:  # GitHub down, repository renamed, no network...
        log.debug(f"Update check skipped: {err}")
        return None
    latest, running = parse_version(location), parse_version(f"/tag/v{current}")
    if latest is None or running is None or latest <= running:
        return None
    newer = ".".join(map(str, latest))
    reminder = f"{now:%Y}-{now.timetuple().tm_yday // REMIND_DAYS}"
    try:
        first = state.should_alert(f"update:{newer}", now, reminder)
    except Exception:
        first = True  # fails open: two e-mails beat none
    if first:
        log.alert(
            f"Defuse {newer} is out; {project_id} runs {current}. Update with `mise run"
            " update`, or raise the module version in your own code. What changed:"
            f" {REPOSITORY}/releases",
            latest=newer,
            running=current,
        )
    return newer
