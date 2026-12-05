"""Helpers shared by all the tools (install, stress, update): no Google library but google-auth.

Repository paths and URL, local commands (git, gcloud, OpenTofu) through an injectable
Runner, login (Application Default Credentials), REST calls through an
AuthorizedSession and project listing.
The deploy/terraform.tfvars format lives in tfvars.py.
"""

import json
import re
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import IO, Any, Protocol

from rich.console import Console

ROOT = Path(__file__).resolve().parents[1]
TFVARS = ROOT / "deploy" / "terraform.tfvars"
REPOSITORY = "https://github.com/leo-kling/terraform-google-defuse"
SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]
PROJECT_ID = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")

console = Console(highlight=False)


# --- Pure helpers -------------------------------------------------------------


def valid_project_id(value: str) -> bool:
    """6-30 chars: lowercase letters, digits, hyphens; starts with a letter."""
    return bool(PROJECT_ID.match(value))


# --- Local commands -----------------------------------------------------------


class Runner(Protocol):
    def __call__(self, command: list[str], *, capture: bool = False) -> tuple[int, str]: ...


def run_command(command: list[str], *, capture: bool = False) -> tuple[int, str]:
    """(exit code, output). Captured: stdout, nothing shown. Uncaptured commands use the
    terminal (tofu, login): their stderr is shown as it comes and also returned, so that
    a caller can tell an error it knows how to wait out (see install.eventarc_not_ready).
    """
    try:
        if capture:
            result = subprocess.run(
                command, cwd=ROOT, capture_output=True, text=True, timeout=60, check=False
            )
            return result.returncode, result.stdout
        errors: list[str] = []
        with subprocess.Popen(command, cwd=ROOT, stderr=subprocess.PIPE, text=True) as process:
            assert process.stderr is not None
            # Prompts go to stdout, untouched: only the error stream is copied.
            copy = threading.Thread(target=_tee, args=(process.stderr, errors), daemon=True)
            copy.start()
            while True:
                try:
                    code = process.wait()
                    copy.join()
                    return code, "".join(errors)
                except KeyboardInterrupt:  # the child got it too: let it stop cleanly
                    console.print("[yellow]Waiting for it to stop cleanly...[/]")
    except FileNotFoundError:
        return 127, ""
    except subprocess.TimeoutExpired:
        return 124, ""


def _tee(stream: IO[str], into: list[str]) -> None:
    for line in stream:
        sys.stderr.write(line)
        sys.stderr.flush()
        into.append(line)


def tofu_commands(yes: bool) -> list[list[str]]:
    """`tofu init` then `tofu apply` in deploy/ (--yes: no OpenTofu confirmation)."""
    apply = ["tofu", "-chdir=deploy", "apply"]
    return [
        # No -upgrade: provider versions stay those of the committed lock file.
        ["tofu", "-chdir=deploy", "init", "-input=false"],
        apply + (["-auto-approve", "-input=false"] if yes else []),
    ]


# --- HTTP ---------------------------------------------------------------------


class Response(Protocol):
    @property
    def status_code(self) -> int: ...
    @property
    def text(self) -> str: ...
    def json(self) -> Any: ...


class Session(Protocol):
    def request(self, method: str, url: str, **kwargs: Any) -> Response: ...


class ApiError(Exception):
    def __init__(self, status: int, message: str, reasons: set[str]) -> None:
        super().__init__(message)
        self.status, self.message, self.reasons = status, message, reasons

    @classmethod
    def parse(cls, status: int, text: str) -> ApiError:
        """From a Google error body: {"error": {"message", "status", "details"}}."""
        try:
            body = json.loads(text)
        except ValueError:
            body = {}
        if isinstance(body, list):  # Firestore wraps some errors in a list
            body = body[0] if body else {}
        error = body.get("error") if isinstance(body, dict) else None
        error = error if isinstance(error, dict) else {}
        message = " ".join(str(error.get("message") or text or f"HTTP {status}").split())
        details = [d for d in error.get("details", []) if isinstance(d, dict)]
        reasons = {str(error.get("status", ""))} | {str(d.get("reason", "")) for d in details}
        return cls(status, message[:300], reasons - {""})

    @property
    def service_disabled(self) -> bool:
        """The API called (or the quota project's) is not enabled."""
        return "SERVICE_DISABLED" in self.reasons or "has not been used in project" in self.message

    @property
    def project_not_ready(self) -> bool:
        """The quota project cannot be used (yet): about 2 minutes after its creation."""
        return (
            "USER_PROJECT_DENIED" in self.reasons
            or "required permission to use project" in self.message
        )


def call(
    session: Session,
    method: str,
    url: str,
    body: dict[str, Any] | None = None,
    params: dict[str, str] | None = None,
) -> dict[str, Any]:
    """One API call; raises ApiError on an HTTP error."""
    response = session.request(method, url, json=body, params=params, timeout=90)
    if response.status_code >= 400:
        raise ApiError.parse(response.status_code, response.text)
    data = response.json() if response.text.strip() else {}
    return data if isinstance(data, dict) else {}


# --- Login --------------------------------------------------------------------


def load_credentials() -> tuple[Any, str]:
    """(refreshed Application Default Credentials, '') or (None, why not)."""
    import google.auth  # noqa: PLC0415 - kept out of the paths that make no call
    from google.auth.exceptions import DefaultCredentialsError, RefreshError  # noqa: PLC0415
    from google.auth.transport.requests import Request  # noqa: PLC0415

    try:
        credentials, _ = google.auth.default(scopes=SCOPES)
        credentials.refresh(Request())  # type: ignore[no-untyped-call]
    except (DefaultCredentialsError, RefreshError) as exc:
        return None, str(exc)
    return credentials, ""


def make_session(credentials: Any, quota_project: str | None, pool: int = 10) -> Session:
    """An authorized session billing quota to `quota_project` (None: no quota project).

    The quota project is sent as the X-Goog-User-Project header.
    """
    from google.auth.transport.requests import AuthorizedSession  # noqa: PLC0415
    from requests.adapters import HTTPAdapter  # noqa: PLC0415

    if hasattr(credentials, "with_quota_project"):
        credentials = credentials.with_quota_project(quota_project)
    session = AuthorizedSession(credentials)  # type: ignore[no-untyped-call]
    session.mount("https://", HTTPAdapter(pool_connections=4, pool_maxsize=pool))
    return session


# --- Projects -----------------------------------------------------------------


def list_projects(session: Session) -> dict[str, str]:
    """ACTIVE projects the account can see: id -> display name."""
    url = "https://cloudresourcemanager.googleapis.com/v3/projects:search"
    projects: dict[str, str] = {}
    params = {"query": "state:ACTIVE", "pageSize": "500"}
    for _ in range(20):  # 10,000 projects is plenty for a prompt
        page = call(session, "GET", url, params=params)
        for project in page.get("projects", []):
            projects[project["projectId"]] = project.get("displayName", "")
        if not page.get("nextPageToken"):
            break
        params["pageToken"] = page["nextPageToken"]
    return projects


def visible_projects(
    credentials: Any, session_for: Callable[[Any, str | None], Session] = make_session
) -> dict[str, str]:
    """list_projects() for a prompt: {} (and a dim note) when listing fails."""
    if credentials is None:
        return {}
    try:
        return list_projects(session_for(credentials, None))
    except Exception as exc:
        console.print(f"[dim]Could not list projects ({exc}): type the id.[/]")
        return {}
