#!/usr/bin/env python3
"""Spend a little REAL money on the services Defuse watches, to see its estimate move.

Defuse's anti-burst guard prices Firestore operations, BigQuery on-demand bytes and
Gemini tokens on Vertex AI (src/defuse/families.py). This tool generates a small,
controlled amount of each, in parallel, on a sandbox project:

  firestore  N writes + N reads + N deletes of tiny docs in `defuse-stress`, in
             Defuse's own database (`defuse`); every doc created is deleted at the end
  bigquery   N uncached queries on a public sample table (10 MB minimum billed each)
  gemini     N short generateContent calls (output capped at 256 tokens)

THE COSTS ARE REAL and billed to the chosen project. The defaults stay around a few
cents; the estimated maximum is shown before anything runs and capped by --max-cost.

One row per generator on a live board (one line per generator without a terminal).
Ctrl-C stops cleanly: pending work is dropped, the docs already created are deleted.
Needs Application Default Credentials (`mise run login`).

Usage: uv run python tools/stress.py [--project ID] [--only firestore,gemini] [--scale X]
  --dry-run       show the plan and exit, without any network call
  --yes           skip the confirmation (typing the project id)
  --max-cost USD  refuse a plan estimated above this (default 1.00)
  --help          every option (counts, model, database, parallelism)
"""

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Protocol

from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.panel import Panel
from rich.progress_bar import ProgressBar
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

TFVARS = Path(__file__).resolve().parents[1] / "deploy" / "terraform.tfvars"
SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]

# Rough USD list prices, deliberately on the HIGH side: they size the plan and the
# live board, nothing else. The real bill is in the billing account's currency, with
# free tiers and credits applied; Defuse itself prices from the live catalog.
PRICES_USD: dict[str, float] = {
    "firestore_write": 0.18 / 100_000,  # per document written
    "firestore_read": 0.06 / 100_000,  # per document read
    "firestore_delete": 0.02 / 100_000,  # per document deleted
    "bigquery_tib": 6.25,  # on-demand analysis, per TiB billed (10 MB minimum per query)
    # Flash-class upper bounds. Checked on a real project (2026-12): Defuse priced
    # gemini-3.8-flash output at about 7.5 EUR/M with its regional SKU.
    "gemini_input_token": 1.00 / 1_000_000,
    "gemini_output_token": 10.00 / 1_000_000,  # output, thinking tokens included
}
TIB = 1024**4
BQ_MIN_BYTES = 10 * 1024**2  # every query bills at least 10 MB; the table is smaller
BQ_MAX_BYTES = 100 * 1024**2  # maximumBytesBilled: BigQuery refuses anything bigger
BQ_QUERY = "SELECT word, word_count FROM `bigquery-public-data.samples.shakespeare`"
GEMINI_PROMPT = "In one short sentence, what is a billing kill switch?"
GEMINI_INPUT_TOKENS = 100  # upper bound for the prompt above
GEMINI_MAX_OUTPUT_TOKENS = 256  # maxOutputTokens, which includes thinking tokens
FIRESTORE_COLLECTION = "defuse-stress"
MAX_CONSECUTIVE_ERRORS = 10  # then the generator gives up (API off, no permission...)
GENERATORS = ("firestore", "bigquery", "gemini")
APIS = {
    "firestore": "firestore.googleapis.com",
    "bigquery": "bigquery.googleapis.com",
    "gemini": "aiplatform.googleapis.com",
}
PROJECT_ID = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")

console = Console(highlight=False)


# --- Pure helpers -------------------------------------------------------------


def valid_project_id(value: str) -> bool:
    """6-30 chars: lowercase letters, digits, hyphens; starts with a letter."""
    return bool(PROJECT_ID.match(value))


def parse_tfvars(text: str) -> dict[str, str]:
    """Top-level `key = "string"` assignments of a tfvars file (comments ignored)."""
    return dict(re.findall(r'^[ \t]*(\w+)[ \t]*=[ \t]*"([^"]*)"', text, re.MULTILINE))


def gemini_cost(input_tokens: int, output_tokens: int) -> float:
    return (
        input_tokens * PRICES_USD["gemini_input_token"]
        + output_tokens * PRICES_USD["gemini_output_token"]
    )


def bigquery_cost(bytes_billed: int) -> float:
    return max(bytes_billed, BQ_MIN_BYTES) / TIB * PRICES_USD["bigquery_tib"]


def estimate(name: str, count: int) -> float:
    """Estimated maximum cost in USD of `count` units of a generator."""
    if name == "firestore":
        per_doc = sum(PRICES_USD[f"firestore_{op}"] for op in ("write", "read", "delete"))
        return count * per_doc
    if name == "bigquery":
        return count * bigquery_cost(BQ_MIN_BYTES)
    return count * gemini_cost(GEMINI_INPUT_TOKENS, GEMINI_MAX_OUTPUT_TOKENS)


@dataclass(frozen=True, slots=True)
class Step:
    name: str
    count: int  # docs, queries or calls
    ops: int  # API calls it makes
    max_cost: float
    detail: str


def build_plan(
    counts: dict[str, int], only: Iterable[str], scale: float, database: str, model: str
) -> list[Step]:
    """One step per selected generator with a non-zero count, in GENERATORS order."""
    steps = []
    for name in GENERATORS:
        n = math.ceil(counts[name] * scale)
        if name not in only or n <= 0:
            continue
        detail = {
            "firestore": f"{n} writes + {n} reads + {n} deletes in {database}/"
            f"{FIRESTORE_COLLECTION}",
            "bigquery": f"{n} uncached queries on samples.shakespeare (US)",
            "gemini": f"{n} calls to {model}, max {GEMINI_MAX_OUTPUT_TOKENS} output tokens",
        }[name]
        ops = 3 * n if name == "firestore" else n
        steps.append(Step(name, n, ops, estimate(name, n), detail))
    return steps


def next_steps(project: str, region: str) -> list[str]:
    """How to see Defuse react, right after the run."""
    log_filter = (
        'resource.type="cloud_run_revision" AND resource.labels.service_name="defuse-anti-burst"'
        ' AND jsonPayload.message:"Anti-burst estimate"'
    )
    return [
        "Cloud Monitoring metrics lag a few minutes, and Defuse's anti-burst runs every"
        " 5 minutes. To check right away, wait ~5 minutes, then:",
        f"  gcloud scheduler jobs run defuse-anti-burst --project {project} --location {region}",
        f"  gcloud logging read '{log_filter}' --project {project} --freshness 1h --limit 5"
        " --format 'value(timestamp, jsonPayload.message)'",
        'To make Defuse alert on this traffic, set action = "NONE" FIRST, then a low'
        " anti_burst_rolling_limit (e.g. 0.05) in deploy/terraform.tfvars, and"
        " `mise run deploy`. Without NONE, Defuse really cuts billing.",
    ]


# --- Generator state ------------------------------------------------------------


@dataclass
class Job:
    """One generator's progress, as the board shows it. Updated from worker threads."""

    step: Step
    state: str = "pending"  # pending | running | done | stopped | aborted
    done: int = 0
    errors: int = 0
    consecutive: int = 0
    cost: float = 0.0
    usage: dict[str, int] = field(default_factory=dict)
    last_error: str = ""
    note: str = ""
    started: float | None = None
    ended: float | None = None
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def success(self, cost: float, **usage: int) -> None:
        with self.lock:
            self.done += 1
            self.consecutive = 0
            self.cost += cost
            for key, value in usage.items():
                self.usage[key] = self.usage.get(key, 0) + value

    def failure(self, message: str) -> None:
        """Count an error; too many in a row abort the generator."""
        with self.lock:
            self.errors += 1
            self.consecutive += 1
            self.last_error = message
            if self.consecutive >= MAX_CONSECUTIVE_ERRORS and self.state == "running":
                self.state = "aborted"

    def finish(self, stopped: bool) -> None:
        with self.lock:
            if self.state == "running":
                self.state = "stopped" if stopped else "done"
            self.ended = time.monotonic()

    def elapsed(self) -> str:
        if self.started is None:
            return ""
        seconds = int((self.ended or time.monotonic()) - self.started)
        return f"{seconds // 60}:{seconds % 60:02d}"

    def usage_label(self) -> str:
        if self.step.name == "bigquery" and "bytes" in self.usage:
            return f"{self.usage['bytes'] / 1024**2:,.0f} MB billed"
        if self.step.name == "gemini" and self.usage:
            u = self.usage
            return f"{u.get('input', 0):,}+{u.get('output', 0):,} tok"
        return self.note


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


def explain(exc: Exception, name: str, project: str, model: str = "", database: str = "") -> str:
    """A short, actionable message for the board."""
    if not isinstance(exc, ApiError):
        return " ".join(f"{type(exc).__name__}: {exc}".split())[:300]
    text, status = exc.message, exc.status
    disabled = "SERVICE_DISABLED" in exc.reasons or "has not been used in project" in text
    hints = (
        (disabled, f"API not enabled: gcloud services enable {APIS[name]} --project {project}"),
        (
            status == 404 and name == "gemini",
            f"model {model!r} not found or not available: pass --model (e.g. gemini-2.5-flash);"
            " list them: gcloud ai model-garden models list --model-filter=gemini",
        ),
        (
            status == 404 and name == "firestore" and "database" in text.lower(),
            f"Firestore database {database!r} not found: deploy Defuse first (mise run deploy)"
            " or pass --firestore-database",
        ),
        (status == 403, f"permission denied: {text}"),
        (status == 429, f"quota exceeded (try a lower --parallel): {text}"),
    )
    return next((hint for matches, hint in hints if matches), f"HTTP {status}: {text}")


def run_ops(
    job: Job,
    ops: Iterable[Callable[[], float]],
    parallel: int,
    stop: threading.Event,
    *,
    describe: Callable[[Exception], str],
    cleanup: bool = False,
) -> None:
    """Run ops `parallel` at a time; each returns its cost. Errors are counted.

    Ops stop on Ctrl-C or when the generator aborts, except cleanup ops (Firestore
    deletes), which only stop after too many consecutive errors of their own.
    """
    if cleanup:
        job.consecutive = 0

    def go_on() -> bool:
        if cleanup:
            return job.consecutive < MAX_CONSECUTIVE_ERRORS
        return job.state == "running" and not stop.is_set()

    def one(op: Callable[[], float]) -> None:
        if not go_on():
            return
        try:
            cost = op()
        except Exception as exc:
            job.failure(describe(exc))
            return
        job.success(cost)

    with ThreadPoolExecutor(max_workers=parallel) as pool:
        list(pool.map(one, ops))


# --- Generators -----------------------------------------------------------------


@dataclass
class Firestore:
    session: Session
    project: str
    database: str
    parallel: int
    created: set[str] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def base(self) -> str:
        return (
            f"https://firestore.googleapis.com/v1/projects/{self.project}/databases/"
            f"{self.database}/documents/{FIRESTORE_COLLECTION}"
        )

    def write(self, doc_id: str) -> float:
        body = {"fields": {"note": {"stringValue": "Defuse stress test, safe to delete"}}}
        call(self.session, "POST", self.base, body, params={"documentId": doc_id})
        with self.lock:
            self.created.add(doc_id)
        return PRICES_USD["firestore_write"]

    def read(self, doc_id: str) -> float:
        call(self.session, "GET", f"{self.base}/{doc_id}")
        return PRICES_USD["firestore_read"]

    def delete(self, doc_id: str) -> float:
        call(self.session, "DELETE", f"{self.base}/{doc_id}")
        with self.lock:
            self.created.discard(doc_id)
        return PRICES_USD["firestore_delete"]

    def run(self, job: Job, stop: threading.Event) -> None:
        describe = partial(explain, name="firestore", project=self.project, database=self.database)
        ids = [uuid.uuid4().hex for _ in range(job.step.count)]
        run_ops(job, [partial(self.write, i) for i in ids], self.parallel, stop, describe=describe)
        written = sorted(self.created)
        reads = [partial(self.read, i) for i in written]
        run_ops(job, reads, self.parallel, stop, describe=describe)
        deletes = [partial(self.delete, i) for i in written]
        run_ops(job, deletes, self.parallel, stop, describe=describe, cleanup=True)
        if self.created:
            job.note = f"{len(self.created)} docs left in {FIRESTORE_COLLECTION}"


@dataclass
class BigQuery:
    session: Session
    project: str
    parallel: int

    def query(self, job: Job) -> float:
        body = {
            "query": BQ_QUERY,
            "useLegacySql": False,
            "useQueryCache": False,
            "location": "US",
            "maximumBytesBilled": str(BQ_MAX_BYTES),
            "maxResults": 1,
            "timeoutMs": 60_000,
            "labels": {"app": "defuse-stress"},
        }
        url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{self.project}/queries"
        result = call(self.session, "POST", url, body)
        billed = int(result.get("totalBytesBilled") or 0) or BQ_MIN_BYTES
        with job.lock:
            job.usage["bytes"] = job.usage.get("bytes", 0) + billed
        return bigquery_cost(billed)

    def run(self, job: Job, stop: threading.Event) -> None:
        describe = partial(explain, name="bigquery", project=self.project)
        ops = [partial(self.query, job) for _ in range(job.step.count)]
        run_ops(job, ops, self.parallel, stop, describe=describe)


@dataclass
class Gemini:
    session: Session
    project: str
    model: str
    parallel: int

    def generate(self, job: Job) -> float:
        url = (
            f"https://aiplatform.googleapis.com/v1/projects/{self.project}/locations/global/"
            f"publishers/google/models/{self.model}:generateContent"
        )
        body = {
            "contents": [{"role": "user", "parts": [{"text": GEMINI_PROMPT}]}],
            "generationConfig": {"maxOutputTokens": GEMINI_MAX_OUTPUT_TOKENS},
            "labels": {"app": "defuse-stress"},
        }
        meta = call(self.session, "POST", url, body).get("usageMetadata", {})
        tokens_in = int(meta.get("promptTokenCount", 0))
        tokens_out = int(meta.get("candidatesTokenCount", 0)) + int(
            meta.get("thoughtsTokenCount", 0)
        )
        with job.lock:
            job.usage["input"] = job.usage.get("input", 0) + tokens_in
            job.usage["output"] = job.usage.get("output", 0) + tokens_out
        return gemini_cost(tokens_in, tokens_out)

    def run(self, job: Job, stop: threading.Event) -> None:
        describe = partial(explain, name="gemini", project=self.project, model=self.model)
        ops = [partial(self.generate, job) for _ in range(job.step.count)]
        run_ops(job, ops, self.parallel, stop, describe=describe)


class Generator(Protocol):
    def run(self, job: Job, stop: threading.Event) -> None: ...


def make_generator(
    name: str, session: Session, project: str, args: argparse.Namespace
) -> Generator:
    if name == "firestore":
        return Firestore(session, project, args.firestore_database, args.parallel)
    if name == "bigquery":
        return BigQuery(session, project, args.parallel)
    return Gemini(session, project, args.model, args.parallel)


def run_job(job: Job, generator: Generator, stop: threading.Event) -> None:
    job.started, job.state = time.monotonic(), "running"
    try:
        generator.run(job, stop)
    except Exception as exc:  # a bug, not an API error: show it, don't hang the board
        job.failure(f"{type(exc).__name__}: {exc}")
        job.state = "aborted"
    finally:
        job.finish(stop.is_set())


# --- Google Cloud plumbing --------------------------------------------------------


def authenticate() -> Any:
    """Refreshed Application Default Credentials, or None."""
    import google.auth  # noqa: PLC0415 - kept out of the dry-run path
    from google.auth.exceptions import DefaultCredentialsError, RefreshError  # noqa: PLC0415
    from google.auth.transport.requests import Request  # noqa: PLC0415

    try:
        credentials, _ = google.auth.default(scopes=SCOPES)
        credentials.refresh(Request())  # type: ignore[no-untyped-call]
    except (DefaultCredentialsError, RefreshError) as exc:
        console.print(f"[red]No valid Application Default Credentials:[/] {exc}")
        return None
    return credentials


def account_of(credentials: Any) -> str:
    """The authenticated account, best effort ('' if unknown)."""
    found = getattr(credentials, "account", "") or getattr(credentials, "service_account_email", "")
    if found or not (gcloud := shutil.which("gcloud")):
        return str(found)
    try:
        result = subprocess.run(
            [gcloud, "config", "get-value", "account"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return ""
    return result.stdout.strip()


def make_session(credentials: Any, quota_project: str | None, pool: int = 10) -> Session:
    """An authorized session billing quota to `quota_project` (None: no quota project)."""
    from google.auth.transport.requests import AuthorizedSession  # noqa: PLC0415
    from requests.adapters import HTTPAdapter  # noqa: PLC0415

    if hasattr(credentials, "with_quota_project"):
        credentials = credentials.with_quota_project(quota_project)
    session = AuthorizedSession(credentials)  # type: ignore[no-untyped-call]
    session.mount("https://", HTTPAdapter(pool_connections=4, pool_maxsize=pool))
    return session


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


def choose_project(given: str | None, credentials: Any, default: str) -> str | None:
    """--project, or an autocomplete prompt that also accepts any typed id."""
    if given:
        return given
    if not sys.stdin.isatty():
        console.print("[red]No terminal to prompt: pass --project.[/]")
        return None
    projects: dict[str, str] = {}
    if credentials is not None:
        try:
            projects = list_projects(make_session(credentials, None))
        except Exception as exc:
            console.print(f"[dim]Could not list projects ({exc}): type the id.[/]")
    import questionary  # noqa: PLC0415

    answer = questionary.autocomplete(
        "Project to stress (Tab completes, any id accepted):",
        choices=sorted(projects),
        default=default,
        meta_information=projects,
        validate=lambda v: valid_project_id(v.strip()) or "Not a valid project id.",
    ).ask()
    return str(answer).strip() if answer else None


# --- Display -------------------------------------------------------------------

STYLES = {
    "pending": "dim",
    "running": "cyan",
    "done": "bold green",
    "stopped": "yellow",
    "aborted": "bold red",
}
ICONS = {"pending": "·", "done": "✔", "stopped": "■", "aborted": "✘"}


def plan_table(steps: list[Step]) -> Table:
    table = Table(title="Plan", title_justify="left")
    table.add_column("generator")
    table.add_column("what")
    table.add_column("API calls", justify="right")
    table.add_column("est. max (USD)", justify="right")
    for step in steps:
        table.add_row(step.name, step.detail, f"{step.ops:,}", f"${step.max_cost:.4f}")
    total = sum(s.max_cost for s in steps)
    table.add_row("[bold]total[/]", "", f"{sum(s.ops for s in steps):,}", f"[bold]${total:.4f}")
    return table


def board(jobs: list[Job]) -> RenderableType:
    table = Table.grid(padding=(0, 1))  # fits 80 columns
    table.add_column(width=1)
    table.add_column(min_width=9)  # name
    table.add_column(min_width=7)  # state
    table.add_column(width=10)  # bar
    for justify in ("right", "right", "left", "right", "right"):  # done, err, usage, $, time
        table.add_column(justify=justify, no_wrap=True)
    for job in jobs:
        style = STYLES[job.state]
        icon = (
            Spinner("dots", style="cyan")
            if job.state == "running"
            else Text(ICONS[job.state], style=style)
        )
        table.add_row(
            icon,
            Text(job.step.name, style=style),
            Text(job.state, style=style),
            ProgressBar(total=job.step.ops, completed=job.done, width=10),
            f"{job.done:,}/{job.step.ops:,}",
            Text(f"{job.errors} err", style="red" if job.errors else "dim"),
            Text(job.usage_label(), style="dim"),
            f"${job.cost:.4f}",
            Text(job.elapsed(), style="dim"),
        )
    lines: list[RenderableType] = [table]
    for job in jobs:
        if job.last_error:
            lines.append(Text(f"  {job.step.name}: {job.last_error}", style="red"))
    spent = sum(j.cost for j in jobs)
    planned = sum(j.step.max_cost for j in jobs)
    lines.append(Text(f"\nestimated so far ${spent:.4f} (max ${planned:.4f})", style="bold"))
    return Group(*lines)


def watch(futures: list[Future[None]], stop: threading.Event, tick: Callable[[], None]) -> None:
    """Wait for the generators. 1st Ctrl-C: stop cleanly. 2nd: re-raised."""
    while not all(f.done() for f in futures):
        try:
            tick()
            time.sleep(0.125)
        except KeyboardInterrupt:
            if stop.is_set():
                raise
            stop.set()
            console.print("[yellow]Stopping: finishing in-flight calls, deleting test docs...[/]")
    tick()


def run_all(pairs: list[tuple[Job, Generator]], stop: threading.Event) -> None:
    jobs = [job for job, _ in pairs]
    pool = ThreadPoolExecutor(max_workers=len(pairs))
    futures = [pool.submit(run_job, job, gen, stop) for job, gen in pairs]
    try:
        if sys.stdout.isatty():
            with Live(board(jobs), console=console, refresh_per_second=8) as live:
                watch(futures, stop, lambda: live.update(board(jobs)))
        else:
            reported: set[str] = set()

            def tick() -> None:
                for job in jobs:
                    if job.ended is not None and job.step.name not in reported:
                        reported.add(job.step.name)
                        print(
                            f"{job.step.name}: {job.state} {job.done}/{job.step.ops} ops, "
                            f"{job.errors} errors, ${job.cost:.4f} ({job.elapsed()})"
                            + (f" - {job.last_error}" if job.last_error else ""),
                            flush=True,
                        )

            watch(futures, stop, tick)
    except KeyboardInterrupt:
        console.print(f"[red]Interrupted: test docs may remain in {FIRESTORE_COLLECTION}.[/]")
        os._exit(130)
    pool.shutdown()


def summary(jobs: list[Job]) -> Table:
    table = Table(title="Summary", title_justify="left")
    for column in ("generator", "state", "ops", "errors", "usage", "est. cost (USD)"):
        table.add_column(column, justify="left" if column in ("generator", "state") else "right")
    for job in jobs:
        table.add_row(
            job.step.name,
            Text(job.state, style=STYLES[job.state]),
            f"{job.done:,}",
            str(job.errors),
            job.usage_label(),
            f"${job.cost:.4f}",
        )
    table.add_row("[bold]total[/]", "", "", "", "", f"[bold]${sum(j.cost for j in jobs):.4f}")
    return table


# --- Main ---------------------------------------------------------------------


def parse_args(argv: list[str] | None, tfvars: dict[str, str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate a small amount of REAL paid usage on the services Defuse watches."
    )
    add = parser.add_argument
    add("--project", help="project id (default: prompt, suggesting deploy/terraform.tfvars)")
    add("--region", default=tfvars.get("region", "us-central1"), help="Defuse's region")
    add("--only", default=",".join(GENERATORS), help="comma list among " + ", ".join(GENERATORS))
    add("--scale", type=float, default=1.0, help="multiply every count (default 1)")
    add("--firestore-docs", type=int, default=500, help="docs written, read, deleted")
    add("--bigquery-queries", type=int, default=20)
    add("--gemini-calls", type=int, default=20)
    add("--firestore-database", default="defuse", help="default: Defuse's state database")
    add("--model", default="gemini-3.8-flash", help="Gemini model id on Vertex AI")
    add("--parallel", type=int, default=8, help="concurrent calls per generator (default 8)")
    add("--max-cost", type=float, default=1.0, help="refuse plans above this, USD")
    add("--dry-run", action="store_true", help="show the plan only, no network call")
    add("--yes", "-y", action="store_true", help="no confirmation prompt")
    args = parser.parse_args(argv)
    args.only = {name.strip() for name in args.only.split(",") if name.strip()}
    if unknown := args.only - set(GENERATORS):
        parser.error(f"--only: unknown {', '.join(sorted(unknown))}")
    if args.scale <= 0 or not 1 <= args.parallel <= 64:
        parser.error("--scale must be > 0 and --parallel between 1 and 64")
    if args.project and not valid_project_id(args.project):
        parser.error(f"--project: {args.project!r} is not a valid project id")
    return args


def main(argv: list[str] | None = None) -> int:
    tfvars = parse_tfvars(TFVARS.read_text()) if TFVARS.is_file() else {}
    args = parse_args(argv, tfvars)
    counts = {
        "firestore": args.firestore_docs,
        "bigquery": args.bigquery_queries,
        "gemini": args.gemini_calls,
    }
    steps = build_plan(counts, args.only, args.scale, args.firestore_database, args.model)
    if not steps:
        console.print("[red]Nothing to run: every selected count is 0.[/]")
        return 1
    total = sum(s.max_cost for s in steps)

    console.print("[bold]Defuse stress test[/] - real usage on the services Defuse watches")
    console.print(
        Panel(
            "This generates [bold]REAL costs[/], billed to the project you choose.\n"
            f"Estimated maximum: [bold]${total:.4f}[/] (rough USD list prices, upper bound;"
            " the bill is in your billing account's currency). Use a sandbox project.",
            title="WARNING",
            border_style="bold red",
            style="yellow",
        )
    )

    credentials = None
    if not args.dry_run:  # the dry run makes no network call at all
        credentials = authenticate()
        if credentials is None:
            console.print("Run [bold]mise run login[/] (or gcloud auth application-default login).")
            return 1
        console.print(f"Authenticated as [bold]{account_of(credentials) or 'unknown'}[/]")

    project = choose_project(args.project, credentials, tfvars.get("project_id", ""))
    if not project:
        return 1
    return run(args, steps, credentials, project)


def confirmed(project: str) -> bool:
    """The user typed the project id, like GitHub's destructive confirmations."""
    if not sys.stdin.isatty():
        console.print("[red]No terminal to confirm: pass --yes.[/]")
        return False
    try:
        typed = console.input(f"Type [bold]{project}[/] to spend real money on it: ")
    except EOFError, KeyboardInterrupt:
        typed = ""
    if typed.strip() != project:
        console.print("Cancelled.")
    return typed.strip() == project


def run(args: argparse.Namespace, steps: list[Step], credentials: Any, project: str) -> int:
    """Show the plan, confirm, generate, report."""
    total = sum(s.max_cost for s in steps)
    console.print(f"Project: [bold]{project}[/]")
    console.print(plan_table(steps))
    if total > args.max_cost:
        console.print(f"[red]Estimate ${total:.4f} exceeds --max-cost {args.max_cost:.2f}.[/]")
        if not args.dry_run:
            return 1
    if args.dry_run:
        console.print("[dim]Dry run: nothing was called.[/]")
        return 0
    if not args.yes and not confirmed(project):
        return 1

    stop = threading.Event()
    pairs: list[tuple[Job, Generator]] = []
    for step in steps:
        session = make_session(credentials, project, pool=args.parallel + 2)
        pairs.append((Job(step), make_generator(step.name, session, project, args)))
    run_all(pairs, stop)

    jobs = [job for job, _ in pairs]
    console.print(summary(jobs))
    console.print("[dim]Estimates from USD list prices; see the billing reports for the bill.[/]")
    for line in next_steps(project, args.region):  # unwrapped: commands stay copyable
        console.print(line, soft_wrap=True, markup=False)
    return 130 if stop.is_set() else int(any(j.state == "aborted" for j in jobs))


if __name__ == "__main__":
    sys.exit(main())
