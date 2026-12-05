#!/usr/bin/env python3
"""Install (or update) Defuse on a Google Cloud project, in one guided run.

  1. tools       tofu and gcloud on PATH (`mise install` provides both)
  2. login       Application Default Credentials (what OpenTofu uses) and the gcloud
                 account; offers to run `gcloud auth login --update-adc` if missing
  3. project     --project, or a picker over the projects you can see
  4. pre-flight  enables cloudresourcemanager + cloudbilling (OpenTofu needs them
                 before it can even plan), checks that billing is linked, reads the
                 billing account currency
  5. questions   budget, action, e-mails, region, optional rolling window, API
                 call guard, notification channel (Slack...) and daily Gemini
                 review. Defaults come from
                 deploy/terraform.tfvars: re-running the installer is how you
                 change the settings
  6. tfvars      writes deploy/terraform.tfvars (the previous one is kept as .bak)
  7. deploy      summary, then `tofu init` and `tofu apply` (OpenTofu shows its plan
                 and asks for "yes")

Every question has a flag that skips it, and --yes skips the confirmations, so the
installer also runs without a terminal (CI, scripts) when given enough flags.

Usage: mise run install [--project ID] [--budget 50] [--action DISABLE_BILLING|SHUTDOWN|NONE]
         [--emails me@example.com,you@example.com] [--region europe-west1]
         [--rolling-limit 5|off] [--rolling-hours 24]
         [--api-calls-limit 100000|off] [--api-calls-window-hours 1]
         [--api-calls-action ALERT|KILL] [--notification-channel NAME|off]
         [--ai-review on|off] [--yes] [--no-apply]
  --no-apply  write deploy/terraform.tfvars and stop (deploy later: mise run deploy)
"""

import argparse
import json
import math
import re
import shutil
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn, Protocol

from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

import gcp
from gcp import ApiError, Session, call, console

ROOT = Path(__file__).resolve().parents[1]
SERVICE_USAGE = "https://serviceusage.googleapis.com/v1"
CLOUD_BILLING = "https://cloudbilling.googleapis.com/v1"
MONITORING = "https://monitoring.googleapis.com/v3"
# OpenTofu enables every other API itself, but needs these two to plan at all:
# reading the project (google_project_service) and its billing account.
BOOTSTRAP_APIS = ("cloudresourcemanager.googleapis.com", "cloudbilling.googleapis.com")
REPOSITORY = "https://github.com/leo-kling/terraform-google-defuse"
README = f"{REPOSITORY}#after-the-kill-switch-fired"

ACTIONS = {
    "DISABLE_BILLING": "unlinks the billing account: paid resources stop, data is usually kept",
    "SHUTDOWN": "unlinks billing, then DELETES the project (it can be restored for 30 days)",
    "NONE": "alert only: e-mails, never cuts anything",
}
GUARD_ACTIONS = {
    "ALERT": "e-mail only",
    "KILL": "run the kill switch action",
}
REGIONS = {
    "us-central1": "Iowa",
    "us-east1": "South Carolina",
    "us-east4": "Virginia",
    "us-west1": "Oregon",
    "northamerica-northeast1": "Montréal",
    "southamerica-east1": "São Paulo",
    "europe-west1": "Belgium",
    "europe-west2": "London",
    "europe-west3": "Frankfurt",
    "europe-west4": "Netherlands",
    "europe-west6": "Zurich",
    "europe-west9": "Paris",
    "europe-southwest1": "Madrid",
    "asia-northeast1": "Tokyo",
    "asia-south1": "Mumbai",
    "asia-southeast1": "Singapore",
    "australia-southeast1": "Sydney",
}
REGION = re.compile(r"^[a-z]+-[a-z]+[0-9]+$")  # the module's own validation
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
CHANNEL = re.compile(r"^projects/[^/]+/notificationChannels/[^/]+$")  # the module's validation
MAX_EMAILS = 5
MAX_HOURS = 744  # usage metrics are kept 6 weeks
OFF = "off"  # flag value turning an optional guard off

# deploy/variables.tf, in the order they are written. Values equal to these defaults
# are left out of the file, so it only says what differs.
VARIABLES = (
    "project_id",
    "monthly_budget",
    "action",
    "alert_emails",
    "notification_channels",
    "region",
    "billing_account",
    "anti_burst_enabled",
    "anti_burst_rolling_limit",
    "anti_burst_rolling_hours",
    "api_calls_limit",
    "api_calls_window_hours",
    "api_calls_action",
    "unpriced_action",
    "ai_review_enabled",
)
REQUIRED = ("project_id", "monthly_budget", "alert_emails")
DEFAULTS: dict[str, Any] = {
    "action": "DISABLE_BILLING",
    "region": "us-central1",
    "billing_account": None,
    "anti_burst_enabled": True,
    "anti_burst_rolling_limit": None,
    "anti_burst_rolling_hours": 24,
    "api_calls_limit": None,
    "api_calls_window_hours": 1,
    "api_calls_action": "ALERT",
    "unpriced_action": "ALERT",
    "ai_review_enabled": False,
}
# Not asked: kept as they are in the previous file.
NOT_ASKED = ("billing_account", "anti_burst_enabled")
HEADER = """\
# Defuse settings, written by `mise run install`. Re-run it to change them, or edit
# this file and run `mise run deploy`. Variables left out keep their default
# (deploy/variables.tf)."""


class InstallError(Exception):
    """Stops the installer with a message (rich markup) for the user."""


# --- tfvars: parse and render ---------------------------------------------------------

TOKEN = re.compile(
    r"""
    (?P<space>\s+|\#[^\n]*|//[^\n]*|/\*.*?\*/)
    |(?P<string>"(?:[^"\\\n]|\\.)*")
    |(?P<number>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)
    |(?P<word>[A-Za-z_][\w-]*)
    |(?P<punct>[=\[\],{}:])
    |(?P<other>.)
    """,
    re.VERBOSE | re.DOTALL,
)


class TfvarsError(ValueError):
    pass


def parse_tfvars(text: str) -> dict[str, Any]:
    """`key = value` assignments: strings, numbers, true/false/null, lists and maps of them.

    Anything else (expressions, heredocs) raises TfvarsError.
    """
    tokens = [
        (m.lastgroup or "", m.group()) for m in TOKEN.finditer(text) if m.lastgroup != "space"
    ]
    for kind, value in tokens:
        if kind == "other":
            raise TfvarsError(f"unsupported syntax near {value!r}")
    values: dict[str, Any] = {}
    i = 0

    def value_at(i: int) -> tuple[Any, int]:
        if i >= len(tokens):
            raise TfvarsError("missing value at the end of the file")
        kind, text = tokens[i]
        if kind == "string":
            try:
                return json.loads(text).replace("$${", "${").replace("%%{", "%{"), i + 1
            except ValueError as exc:
                raise TfvarsError(f"bad string {text}") from exc
        if kind == "number":
            number = float(text)
            return (int(number) if number.is_integer() and "." not in text else number), i + 1
        if kind == "word" and text in {"true", "false", "null"}:
            return {"true": True, "false": False, "null": None}[text], i + 1
        if text == "[":
            return items_at(i + 1)
        if text == "{":
            return entries_at(i + 1)
        raise TfvarsError(f"unsupported value {text!r}")

    def items_at(i: int) -> tuple[list[Any], int]:
        """The list whose first item is at i (just after `[`)."""
        items: list[Any] = []
        while i < len(tokens) and tokens[i][1] != "]":
            item, i = value_at(i)
            items.append(item)
            if i < len(tokens) and tokens[i][1] == ",":
                i += 1
            elif i < len(tokens) and tokens[i][1] != "]":
                raise TfvarsError(f"expected , or ] near {tokens[i][1]!r}")
        if i >= len(tokens):
            raise TfvarsError("unclosed [")
        return items, i + 1

    def entries_at(i: int) -> tuple[dict[str, Any], int]:
        """The map whose first key is at i (just after `{`)."""
        entries: dict[str, Any] = {}
        while i < len(tokens) and tokens[i][1] != "}":
            (kind, key), sep = tokens[i], tokens[i + 1] if i + 1 < len(tokens) else ("", "")
            if kind not in {"word", "string"} or sep[1] not in {"=", ":"}:
                raise TfvarsError(f"expected `key = value` in a map near {key!r}")
            entries[json.loads(key) if kind == "string" else key], i = value_at(i + 2)
            if i < len(tokens) and tokens[i][1] == ",":
                i += 1
        if i >= len(tokens):
            raise TfvarsError("unclosed {")
        return entries, i + 1

    while i < len(tokens):
        (kind, key), equals = tokens[i], tokens[i + 1] if i + 1 < len(tokens) else ("", "")
        if kind != "word" or equals[1] != "=":
            raise TfvarsError(f"expected `name = value` near {key!r}")
        values[key], i = value_at(i + 2)
    return values


def hcl(value: Any) -> str:
    """One value in HCL syntax."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, int | float):
        return fmt_number(value)
    if isinstance(value, list | tuple):
        return "[" + ", ".join(hcl(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{hcl_key(k)} = {hcl(v)}" for k, v in value.items()) + " }"
    return json.dumps(str(value), ensure_ascii=False).replace("${", "$${").replace("%{", "%%{")


def hcl_key(key: str) -> str:
    """A map key: bare when it is an identifier, else quoted."""
    return key if re.fullmatch(r"[A-Za-z_][\w-]*", key) else hcl(key)


def assignment(key: str, value: Any) -> str:
    """`key = value`; a map gets one line per entry, aligned like `tofu fmt` does."""
    if not isinstance(value, dict) or not value:
        return f"{key} = {hcl(value)}"
    width = max(len(hcl_key(k)) for k in value)
    entries = [f"  {hcl_key(k).ljust(width)} = {hcl(v)}" for k, v in value.items()]
    return "\n".join([f"{key} = {{", *entries, "}"])


def fmt_number(value: float) -> str:
    """50, 12.5, 100000: no trailing .0, no exponent."""
    if float(value).is_integer():
        return str(int(value))
    return repr(float(value))


def comments(values: dict[str, Any], currency: str) -> list[tuple[tuple[str, ...], str]]:
    """(variables, comment above them), in file order."""
    action = values.get("action", DEFAULTS["action"])
    return [
        (("project_id",), "Project to protect."),
        (
            ("monthly_budget",),
            "Monthly budget, in the billing account currency"
            + (f" ({currency})" if currency else "")
            + ". Reaching it triggers the action.",
        ),
        (("action",), f"{action}: {ACTIONS.get(action, '?')}."),
        (
            ("alert_emails",),
            "Who gets Defuse alerts (1 to 5). Billing admins also get the budget e-mails.",
        ),
        (
            ("notification_channels",),
            "Extra alert channels (Slack, Google Chat, PagerDuty...), created once in the"
            " Cloud Monitoring console, by full name. all: every Defuse alert; kill_switch,"
            " alerts, silence: one kind only. alert_emails still get everything.",
        ),
        (("region",), "Where the functions and the Firestore database run."),
        (("billing_account",), "Billing account paying for the project."),
        (("anti_burst_enabled",), "Usage-based estimate every 5 minutes (false: budgets only)."),
        (
            ("anti_burst_rolling_limit", "anti_burst_rolling_hours"),
            "Rolling window: also act when the estimated spend over the last"
            " anti_burst_rolling_hours reaches this amount.",
        ),
        (
            ("api_calls_limit", "api_calls_window_hours", "api_calls_action"),
            "API call guard: Google API requests made in the project over the last"
            " api_calls_window_hours, every service included (even the ones Defuse cannot"
            " price, like the Gemini API or Maps). ALERT e-mails, KILL runs the action.",
        ),
        (
            ("unpriced_action",),
            "Usage Defuse cannot price (no catalog SKU matches it, so it is not in the"
            " estimate): ALERT e-mails once a month, KILL runs the action.",
        ),
        (
            ("ai_review_enabled",),
            "Daily review by Gemini: e-mails a warning if the last 8 days look wrong."
            " Advice only, it never cuts billing.",
        ),
    ]


def render_tfvars(values: dict[str, Any], currency: str = "") -> str:
    """deploy/terraform.tfvars: a comment above each group, unknown variables last."""
    lines = HEADER.splitlines()
    for keys, comment in comments(values, currency):
        present = [k for k in keys if k in values]
        if present:
            lines += ["", *textwrap.wrap(comment, 86, initial_indent="# ", subsequent_indent="# ")]
            lines += [assignment(k, values[k]) for k in present]
    if extra := [k for k in values if k not in VARIABLES]:
        lines += ["", "# Kept from the previous file."]
        lines += [assignment(k, values[k]) for k in extra]
    return "\n".join(lines) + "\n"


# --- Answers: validation -------------------------------------------------------------


def parse_amount(text: str) -> float:
    """A positive amount; `12,5` is read as 12.5."""
    raw = str(text).strip().replace(" ", "").replace("_", "")
    if raw.count(",") == 1 and "." not in raw:
        raw = raw.replace(",", ".")
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"Not a number: {text!r}.") from None
    if not math.isfinite(value) or value <= 0:
        raise ValueError("Must be greater than 0.")
    return value


def parse_hours(text: str) -> float:
    """A window length in hours, 1 to 744."""
    try:
        value = float(str(text).strip())
    except ValueError:
        raise ValueError(f"Not a number of hours: {text!r}.") from None
    if not 1 <= value <= MAX_HOURS:
        raise ValueError(f"Must be between 1 and {MAX_HOURS} hours.")
    return value


def parse_calls(text: str) -> int:
    """A positive number of API calls; 100000, 100_000 and 100,000 are accepted."""
    raw = re.sub(r"[\s_,']", "", str(text))
    if not raw.isdigit() or int(raw) <= 0:
        raise ValueError(f"Must be a whole number of calls greater than 0, not {text!r}.")
    return int(raw)


def parse_emails(text: str) -> list[str]:
    """1 to 5 addresses, separated by commas, semicolons or spaces."""
    emails = list(dict.fromkeys(e for e in re.split(r"[,;\s]+", str(text)) if e))
    if bad := [e for e in emails if not EMAIL.match(e)]:
        raise ValueError(f"Not an e-mail address: {', '.join(bad)}.")
    if not 1 <= len(emails) <= MAX_EMAILS:
        raise ValueError(f"Give 1 to {MAX_EMAILS} addresses (got {len(emails)}).")
    return emails


def parse_region(text: str) -> str:
    region = str(text).strip().lower()
    if not REGION.match(region):
        raise ValueError(f"Not a region: {text!r} (e.g. us-central1, europe-west1).")
    return region


def parse_channel(text: str) -> str:
    """A full notification channel name: projects/PROJECT/notificationChannels/ID."""
    name = str(text).strip()
    if not CHANNEL.match(name):
        raise ValueError(
            f"Not a channel name: {text!r} (expected projects/PROJECT/notificationChannels/ID)."
        )
    return name


def channel_id(name: str) -> str:
    """projects/P/notificationChannels/ID -> ID."""
    return name.rsplit("/", 1)[1]


def parse_channel_map(value: Any) -> dict[str, list[str]]:
    """notification_channels from terraform.tfvars: kind -> names, empty lists dropped.

    Only the shape is checked: kinds and names are kept as written (OpenTofu validates
    them), so a typo is reported by the deploy instead of being silently dropped here.
    """
    if not isinstance(value, dict) or not all(
        isinstance(names, list) and all(isinstance(n, str) for n in names)
        for names in value.values()
    ):
        raise ValueError("notification_channels must map a kind to a list of channel names.")
    return {str(kind): list(names) for kind, names in value.items() if names}


def parse_choice(options: dict[str, str]) -> Callable[[str], str]:
    def parse(text: str) -> str:
        value = str(text).strip().upper()
        if value not in options:
            raise ValueError(f"Must be one of {', '.join(options)}, not {text!r}.")
        return value

    return parse


parse_action = parse_choice(ACTIONS)
parse_guard_action = parse_choice(GUARD_ACTIONS)


def validator(parse: Callable[[str], Any]) -> Callable[[str], bool | str]:
    """For questionary: True, or the error message."""

    def validate(text: str) -> bool | str:
        try:
            parse(text)
        except ValueError as exc:
            return str(exc)
        return True

    return validate


def prefill_from(existing: dict[str, Any]) -> dict[str, Any]:
    """The valid answers found in an existing tfvars (invalid ones are dropped)."""
    checks: dict[str, Callable[[Any], Any]] = {
        "project_id": lambda v: v if gcp.valid_project_id(str(v)) else None,
        "monthly_budget": parse_amount,
        "action": parse_action,
        "alert_emails": lambda v: (
            parse_emails(",".join(map(str, v))) if isinstance(v, list) else None
        ),
        "region": parse_region,
        "anti_burst_rolling_limit": parse_amount,
        "anti_burst_rolling_hours": parse_hours,
        "api_calls_limit": parse_calls,
        "api_calls_window_hours": parse_hours,
        "api_calls_action": parse_guard_action,
        "unpriced_action": parse_guard_action,
        "notification_channels": parse_channel_map,
    }
    found: dict[str, Any] = {}
    for key, check in checks.items():
        if existing.get(key) is None or isinstance(existing[key], bool):
            continue
        try:
            value = check(existing[key])
        except ValueError:
            continue
        if value is not None:
            found[key] = value
    if isinstance(existing.get("ai_review_enabled"), bool):
        found["ai_review_enabled"] = existing["ai_review_enabled"]
    return found


# --- Settings -------------------------------------------------------------------------


@dataclass
class Settings:
    project_id: str
    monthly_budget: float
    alert_emails: list[str]
    action: str = "DISABLE_BILLING"
    region: str = "us-central1"
    rolling_limit: float | None = None
    rolling_hours: float = 24
    api_calls_limit: int | None = None
    api_calls_window_hours: float = 1
    api_calls_action: str = "ALERT"
    unpriced_action: str = "ALERT"
    ai_review: bool = False
    # kind (all, kill_switch, alerts, silence) -> channel names. The installer asks for
    # "all" only; the other kinds are kept as they were in the previous file.
    notification_channels: dict[str, list[str]] = field(default_factory=dict)
    # Not asked (billing_account, anti_burst_enabled, variables added by hand):
    # written back as they were.
    kept: dict[str, Any] = field(default_factory=dict)


def tfvars_values(settings: Settings) -> dict[str, Any]:
    """What goes in terraform.tfvars: required variables, and the others when not default."""
    values: dict[str, Any] = {
        "project_id": settings.project_id,
        "monthly_budget": settings.monthly_budget,
        "action": settings.action,
        "alert_emails": list(settings.alert_emails),
        "region": settings.region,
        **{k: v for k, v in settings.kept.items() if k in NOT_ASKED},
    }
    if channels := {k: list(v) for k, v in settings.notification_channels.items() if v}:
        values["notification_channels"] = channels
    if settings.rolling_limit is not None:
        values["anti_burst_rolling_limit"] = settings.rolling_limit
        values["anti_burst_rolling_hours"] = settings.rolling_hours
    if settings.api_calls_limit is not None:
        values["api_calls_limit"] = settings.api_calls_limit
        values["api_calls_window_hours"] = settings.api_calls_window_hours
        values["api_calls_action"] = settings.api_calls_action
    values["unpriced_action"] = settings.unpriced_action
    values["ai_review_enabled"] = settings.ai_review
    # A guard that is on is written whole, even when its window keeps the default.
    shown = {*REQUIRED, *(k for k in values if k.startswith(("anti_burst_rolling", "api_calls")))}
    ordered = {
        k: values[k]
        for k in VARIABLES
        if k in values and (k in shown or DEFAULTS.get(k, object()) != values[k])
    }
    return ordered | {k: v for k, v in settings.kept.items() if k not in VARIABLES}


def kept_from(existing: dict[str, Any], project: str) -> dict[str, Any]:
    """Variables of the previous file that the installer does not ask about."""
    kept = {k: v for k, v in existing.items() if k not in VARIABLES or k in NOT_ASKED}
    if existing.get("project_id") != project:
        kept.pop("billing_account", None)  # it was the other project's
    return kept


def state_project(text: str) -> str:
    """The project an OpenTofu state file still manages resources in ("" if none)."""
    try:
        state = json.loads(text)
    except ValueError:
        return ""
    resources = state.get("resources") if isinstance(state, dict) else None
    for resource in resources if isinstance(resources, list) else []:
        for instance in resource.get("instances") or []:
            project = (instance.get("attributes") or {}).get("project")
            if isinstance(project, str) and project:
                return project
    return ""


def missing_flags(args: argparse.Namespace, prefill: dict[str, Any]) -> list[str]:
    """Flags a run without a terminal needs (e-mails default to the logged-in account)."""
    missing = []
    if not args.project and "project_id" not in prefill:
        missing.append("--project")
    if args.budget is None and "monthly_budget" not in prefill:
        missing.append("--budget")
    if not args.yes:
        missing.append("--yes")
    return missing


def tofu_commands(yes: bool) -> list[list[str]]:
    apply = ["tofu", "-chdir=deploy", "apply"]
    return [
        # No -upgrade: provider versions stay those of the committed lock file.
        ["tofu", "-chdir=deploy", "init", "-input=false"],
        apply + (["-auto-approve", "-input=false"] if yes else []),
    ]


def next_steps(project: str) -> list[str]:
    return [
        "Check your inbox: Google may ask you to confirm the alert e-mail address.",
        f"Test it on a sandbox: `mise run stress --project {project}` generates a little"
        " real usage that Defuse should see within ~10 minutes.",
        "Change a setting: `mise run install` again (or edit deploy/terraform.tfvars, then"
        " `mise run deploy`).",
        "Remove Defuse: `mise run destroy`.",
        f"If it ever fires: README, 'After the kill switch fired' ({README}).",
    ]


FAILURE_HELP = [
    "Permission or 'API not enabled' errors right after enabling something: Google takes"
    " a minute to propagate them. Wait a minute and run `mise run install` again.",
    "You need Owner on the project, and Billing Account Administrator (or Costs Manager)"
    " on its billing account, for the budget.",
    "Credentials expired: `mise run login`, then run the installer again.",
    f"More in the README: {REPOSITORY}#readme",
]


# --- Google Cloud calls (each takes a session) ---------------------------------------------


@dataclass(frozen=True, slots=True)
class Billing:
    account: str  # billingAccounts/XXXXXX-XXXXXX-XXXXXX
    currency: str  # "" when the account cannot be read


def service_states(session: Session, project: str, apis: tuple[str, ...]) -> dict[str, str]:
    """api -> ENABLED / DISABLED."""
    url = f"{SERVICE_USAGE}/projects/{project}/services"
    return {api: str(call(session, "GET", f"{url}/{api}").get("state", "")) for api in apis}


def apis_to_enable(states: dict[str, str]) -> list[str]:
    return [api for api in BOOTSTRAP_APIS if states.get(api) != "ENABLED"]


def enable_apis(
    session: Session,
    project: str,
    apis: list[str],
    sleep: Callable[[float], None],
    timeout: float = 300,
) -> None:
    """services:batchEnable, then poll the long-running operation until done."""
    url = f"{SERVICE_USAGE}/projects/{project}/services:batchEnable"
    operation = call(session, "POST", url, {"serviceIds": apis})
    waited = 0.0
    while not operation.get("done"):
        if waited >= timeout:
            raise InstallError(
                f"Enabling the APIs still runs after {timeout:.0f} s: wait a minute, re-run."
            )
        sleep(3)
        waited += 3
        operation = call(session, "GET", f"{SERVICE_USAGE}/{operation['name']}")
    if error := operation.get("error"):
        message = error.get("message", error) if isinstance(error, dict) else error
        raise InstallError(f"Enabling the APIs failed: {escape(str(message))}")


def retry_propagation[T](fn: Callable[[], T], sleep: Callable[[float], None], tries: int = 7) -> T:
    """Retry while a freshly enabled API still answers SERVICE_DISABLED (about a minute)."""
    for attempt in range(tries):
        try:
            return fn()
        except ApiError as exc:
            if not exc.service_disabled or attempt == tries - 1:
                raise
            sleep(10)
    raise AssertionError("unreachable")


def billing_info(session: Session, project: str) -> dict[str, Any]:
    return call(session, "GET", f"{CLOUD_BILLING}/projects/{project}/billingInfo")


def currency_of(session: Session, account_name: str) -> str:
    return str(call(session, "GET", f"{CLOUD_BILLING}/{account_name}").get("currencyCode", ""))


def list_channels(session: Session, project: str) -> dict[str, str]:
    """The project's notification channels: name -> "Display name (type)".

    Defuse's own e-mail channels (user label app=defuse) are left out: they already get
    every alert.
    """
    url = f"{MONITORING}/projects/{project}/notificationChannels"
    channels: dict[str, str] = {}
    params = {"pageSize": "200"}
    for _ in range(10):  # 2,000 channels is plenty for a prompt
        page = call(session, "GET", url, params=params)
        for channel in page.get("notificationChannels", []):
            name = str(channel.get("name", ""))
            if not CHANNEL.match(name) or (channel.get("userLabels") or {}).get("app") == "defuse":
                continue
            display = str(channel.get("displayName") or channel_id(name))
            channels[name] = f"{display} ({channel.get('type') or 'unknown type'})"
        if not page.get("nextPageToken"):
            break
        params["pageToken"] = str(page["nextPageToken"])
    return channels


def channels_console(project: str) -> str:
    return f"https://console.cloud.google.com/monitoring/alerting/notifications?project={project}"


def no_billing_message(project: str) -> str:
    return (
        f"[bold]Billing is not enabled on {project}.[/]\n\n"
        "Defuse runs on billed services (Cloud Run functions, Cloud Scheduler, a budget):"
        " the project needs a billing account linked before it can be deployed.\n\n"
        "Link one, then run [bold]mise run install[/] again:\n"
        "  gcloud billing accounts list\n"
        f"  gcloud billing projects link {project} --billing-account=ACCOUNT_ID\n"
        f"or in the console: https://console.cloud.google.com/billing/linkedaccount?project={project}"
        "\n\nDid Defuse just cut billing on this project? See the README, 'After the kill"
        " switch fired', before re-linking it."
    )


def explain(exc: ApiError, project: str) -> str:
    """An actionable message for a pre-flight API error."""
    text = escape(exc.message)
    if exc.service_disabled:
        found = re.search(r"[a-z]+\.googleapis\.com", exc.message)
        names = {"Service Usage": "serviceusage", "Cloud Billing": "cloudbilling"}
        api = next((f"{a}.googleapis.com" for n, a in names.items() if n in exc.message), "")
        name = found.group() if found else api or "the API named above"
        return (
            f"API not enabled: {text}\nEnable it: gcloud services enable {name} --project {project}"
        )
    if exc.status == 403:
        return (
            f"Permission denied: {text}\nDefuse needs Owner on {project} (and Billing Account"
            " Administrator or Costs Manager on its billing account)."
        )
    if exc.status == 404:
        return f"Not found: {text}\nCheck the project id ({project}) and that you can see it."
    return f"HTTP {exc.status}: {text}"


# --- Terminal I/O (injectable) ------------------------------------------------------------

Validate = Callable[[str], bool | str]


class Prompter(Protocol):
    def text(self, message: str, default: str, validate: Validate) -> str: ...
    def select(self, message: str, choices: dict[str, str], default: str) -> str: ...
    def confirm(self, message: str, default: bool) -> bool: ...
    def autocomplete(
        self, message: str, choices: dict[str, str], default: str, validate: Validate
    ) -> str: ...


class QuestionaryPrompter:
    """Prompts in the terminal. Ctrl-C raises KeyboardInterrupt."""

    def text(self, message: str, default: str, validate: Validate) -> str:
        import questionary  # noqa: PLC0415

        return str(questionary.text(message, default=default, validate=validate).unsafe_ask())

    def select(self, message: str, choices: dict[str, str], default: str) -> str:
        """choices: value -> description, shown under the list."""
        import questionary  # noqa: PLC0415

        options = [questionary.Choice(v, value=v, description=d) for v, d in choices.items()]
        return str(questionary.select(message, options, default=default).unsafe_ask())

    def confirm(self, message: str, default: bool) -> bool:
        import questionary  # noqa: PLC0415

        return bool(questionary.confirm(message, default=default).unsafe_ask())

    def autocomplete(
        self, message: str, choices: dict[str, str], default: str, validate: Validate
    ) -> str:
        """choices: value -> meta information, shown next to the completion."""
        import questionary  # noqa: PLC0415

        return str(
            questionary.autocomplete(
                message,
                choices=sorted(choices),
                default=default,
                meta_information=choices,
                validate=validate,
            ).unsafe_ask()
        ).strip()


class Runner(Protocol):
    def __call__(self, command: list[str], *, capture: bool = False) -> tuple[int, str]: ...


def run_command(command: list[str], *, capture: bool = False) -> tuple[int, str]:
    """(exit code, stdout if captured). Uncaptured commands use the terminal (tofu, login)."""
    try:
        if capture:
            result = subprocess.run(
                command, cwd=ROOT, capture_output=True, text=True, timeout=60, check=False
            )
            return result.returncode, result.stdout
        with subprocess.Popen(command, cwd=ROOT) as process:
            while True:
                try:
                    return process.wait(), ""
                except KeyboardInterrupt:  # the child got it too: let it stop cleanly
                    console.print("[yellow]Waiting for it to stop cleanly...[/]")
    except FileNotFoundError:
        return 127, ""
    except subprocess.TimeoutExpired:
        return 124, ""


@dataclass
class Env:
    """Everything that touches the outside world, so tests can fake it."""

    prompter: Prompter
    interactive: bool
    runner: Runner = run_command
    which: Callable[[str], str | None] = shutil.which
    load_credentials: Callable[[], tuple[Any, str]] = gcp.load_credentials
    make_session: Callable[[Any, str | None], Session] = gcp.make_session
    sleep: Callable[[float], None] = time.sleep
    tfvars: Path = gcp.TFVARS

    @property
    def backup(self) -> Path:
        return self.tfvars.with_name(self.tfvars.name + ".bak")

    @property
    def state(self) -> Path:
        return self.tfvars.with_name("terraform.tfstate")


# --- Steps ------------------------------------------------------------------------------


class Installer:
    def __init__(self, args: argparse.Namespace, env: Env) -> None:
        self.args, self.env = args, env
        # Channel name -> "Display name (type)", for the summary (when they could be listed).
        self.channel_labels: dict[str, str] = {}

    def confirm(self, message: str, default: bool = True) -> bool:
        if self.args.yes:
            return True
        if not self.env.interactive:
            raise InstallError("No terminal to confirm: pass --yes.")
        return self.env.prompter.confirm(message, default)

    def check_tools(self) -> None:
        if missing := [tool for tool in ("tofu", "gcloud") if not self.env.which(tool)]:
            raise InstallError(
                f"Not found on PATH: {', '.join(missing)}.\n"
                "Run [bold]mise install[/], then [bold]mise run install[/] (mise puts the"
                " tools on PATH)."
            )

    def gcloud_account(self) -> str:
        code, out = self.env.runner(["gcloud", "config", "get-value", "account"], capture=True)
        account = out.strip()
        return account if code == 0 and "@" in account else ""

    def login(self) -> tuple[Any, str]:
        """(ADC credentials, account e-mail); offers to log in when either is missing."""
        for attempt in range(2):
            credentials, error = self.env.load_credentials()
            account = self.gcloud_account()
            if credentials is not None and account:
                adc = str(getattr(credentials, "account", "") or "")
                if adc and adc != account:
                    console.print(
                        f"[yellow]OpenTofu will use {escape(adc)} (Application Default"
                        f" Credentials), gcloud is logged in as {escape(account)}.[/]"
                    )
                console.print(f"✔ Logged in as [bold]{escape(account)}[/]")
                return credentials, account
            if credentials is None:
                console.print(
                    f"[yellow]No valid Application Default Credentials[/] ({escape(error)})"
                )
            if not account:
                console.print("[yellow]gcloud is not logged in.[/]")
            if attempt or not self.env.interactive:
                break
            if not self.confirm("Run `gcloud auth login --update-adc` now (opens a browser)?"):
                break
            code, _ = self.env.runner(["gcloud", "auth", "login", "--update-adc"])
            if code != 0:
                break
        raise InstallError(
            "Not logged in to Google Cloud. Run [bold]mise run login[/], then"
            " [bold]mise run install[/] again."
        )

    def choose_project(self, credentials: Any, default: str) -> str:
        if self.args.project:
            return str(self.args.project)
        if not self.env.interactive:
            return default  # missing_flags() made sure there is one
        projects = gcp.visible_projects(credentials, self.env.make_session)
        return self.env.prompter.autocomplete(
            "Project to protect (Tab completes, any id accepted):",
            projects,
            default,
            lambda v: gcp.valid_project_id(v.strip()) or "Not a valid project id.",
        ).strip()

    def guard_project_switch(self, project: str) -> None:
        """deploy/ keeps ONE state: applying another project removes Defuse from the first.

        The project comes from the state itself, not terraform.tfvars, which may be
        missing or edited. Moving always needs a human in a terminal, even with --yes.
        """
        state = self.env.state
        previous = state_project(state.read_text(errors="replace")) if state.is_file() else ""
        if not previous or previous == project:
            return
        console.print(
            Panel(
                f"deploy/ already runs Defuse on [bold]{previous}[/]. Deploying it on"
                f" {project} instead REMOVES it from {previous}.\nTo protect both, use the"
                " module once per project (README, 'Several projects?').",
                title="Another project",
                border_style="bold red",
            )
        )
        if not self.env.interactive:
            raise InstallError(
                f"Moving Defuse from {previous} to {project} must be confirmed in a terminal."
            )
        if not self.env.prompter.confirm(f"Move Defuse from {previous} to {project}?", False):
            raise InstallError("Cancelled: nothing changed.")

    def preflight(self, session: Session, project: str) -> Billing:
        """Enable the bootstrap APIs, then read billing (account and currency)."""
        try:
            missing = apis_to_enable(service_states(session, project, BOOTSTRAP_APIS))
            if missing:
                console.print("OpenTofu needs these APIs before it can plan: " + ", ".join(missing))
                if not self.confirm(f"Enable them on {project}?"):
                    raise InstallError("Cancelled: the APIs are needed to deploy.")
                with console.status("Enabling APIs..."):
                    enable_apis(session, project, missing, self.env.sleep)
                console.print(f"✔ Enabled {', '.join(missing)}")
            else:
                console.print("✔ Required APIs already enabled")
            info = retry_propagation(lambda: billing_info(session, project), self.env.sleep)
        except ApiError as exc:
            raise InstallError(explain(exc, project)) from exc
        account = str(info.get("billingAccountName") or "")
        if not info.get("billingEnabled") or not account:
            raise InstallError(no_billing_message(project))
        try:
            currency = currency_of(session, account)
        except ApiError as exc:
            console.print(
                f"[yellow]Could not read the billing account currency ({escape(exc.message)})."
                " Deploying needs Billing Account Administrator or Costs Manager on it.[/]"
            )
            currency = ""
        console.print(f"✔ Billing: {account.removeprefix('billingAccounts/')} {currency}".rstrip())
        return Billing(account, currency)

    # Questions ---------------------------------------------------------------------

    def ask(
        self,
        flag: Any,
        name: str,
        default: Any,
        question: Callable[[], Any],
        missing: list[str],
    ) -> Any:
        """The flag, else the question (or the default without a terminal)."""
        if flag is not None:
            return flag
        if self.env.interactive:
            return question()
        if default is None:
            missing.append(name)
        return default

    def ask_text(self, message: str, default: Any, parse: Callable[[str], Any]) -> Any:
        """A text question whose answer `parse` validates and converts."""
        shown = fmt_number(default) if isinstance(default, int | float) else default or ""
        return parse(self.env.prompter.text(message, str(shown), validator(parse)))

    def gather(
        self,
        project: str,
        prefill: dict[str, Any],
        kept: dict[str, Any],
        billing: Billing,
        account: str,
        *,
        session: Session,
    ) -> Settings:
        args, prompter = self.args, self.env.prompter
        missing: list[str] = []
        currency = billing.currency or "billing currency"

        budget = self.ask(
            args.budget,
            "--budget",
            prefill.get("monthly_budget"),
            lambda: self.ask_text(
                f"Monthly budget ({currency}):", prefill.get("monthly_budget"), parse_amount
            ),
            missing,
        )
        action = self.ask_action(project, prefill.get("action", DEFAULTS["action"]))
        default_emails = prefill.get("alert_emails") or (
            [account] if EMAIL.match(account) else None
        )
        emails = self.ask(
            args.emails,
            "--emails",
            default_emails,
            lambda: self.ask_text(
                "Alert e-mails (1 to 5, comma-separated):",
                ", ".join(default_emails or []),
                parse_emails,
            ),
            missing,
        )
        region_default = prefill.get("region", DEFAULTS["region"])
        region = self.ask(
            args.region,
            "--region",
            region_default,
            lambda: parse_region(
                prompter.autocomplete(
                    "Region (Tab completes, any region accepted):",
                    REGIONS,
                    region_default,
                    validator(parse_region),
                )
            ),
            missing,
        )
        if missing:
            raise InstallError(
                "No terminal to ask the questions: run [bold]mise run install[/] in a terminal,"
                f" or pass {', '.join(missing)}."
            )

        rolling_limit, rolling_hours = self.ask_rolling(prefill, budget, currency)
        calls_limit, calls_hours, calls_action = self.ask_api_calls(prefill, action)
        unpriced_action = self.ask_unpriced(prefill, action)
        channels = self.ask_channels(prefill, session, project)
        ai_review = self.ask_ai_review(prefill)
        return Settings(
            project_id=project,
            monthly_budget=budget,
            alert_emails=emails,
            action=action,
            region=region,
            rolling_limit=rolling_limit,
            rolling_hours=rolling_hours,
            api_calls_limit=calls_limit,
            api_calls_window_hours=calls_hours,
            api_calls_action=calls_action,
            unpriced_action=unpriced_action,
            ai_review=ai_review,
            notification_channels=channels,
            kept=kept,
        )

    def ask_action(self, project: str, default: str) -> str:
        """--action or a choice; SHUTDOWN must be confirmed by typing the project id."""
        action = self.args.action
        while True:
            picked = False
            if action is None:
                if not self.env.interactive:
                    action = default
                else:
                    action = self.env.prompter.select(
                        "What should happen when the budget is reached?", ACTIONS, default
                    )
                    picked = True
            if action != "SHUTDOWN":
                return str(action)
            # --yes confirms a SHUTDOWN given by --action or kept from terraform.tfvars,
            # never one just picked in the menu: that one is typed out.
            if self.args.yes and not picked:
                return "SHUTDOWN"
            if not self.env.interactive:
                raise InstallError("SHUTDOWN must be confirmed: pass --yes.")
            console.print(
                Panel(
                    f"SHUTDOWN unlinks billing, then [bold]DELETES {project}[/]: every service"
                    " stops, and the project can only be restored for 30 days.",
                    border_style="bold red",
                )
            )
            typed = self.env.prompter.text(
                f"Type {project} to confirm SHUTDOWN (anything else: choose again):",
                "",
                lambda _v: True,
            )
            if typed.strip() == project:
                return "SHUTDOWN"
            action, default = None, "DISABLE_BILLING"

    def ask_rolling(
        self, prefill: dict[str, Any], budget: float, currency: str
    ) -> tuple[float | None, float]:
        args = self.args
        limit: float | None = prefill.get("anti_burst_rolling_limit")
        hours: float = prefill.get("anti_burst_rolling_hours", DEFAULTS["anti_burst_rolling_hours"])
        if args.rolling_limit is not None:
            limit = None if args.rolling_limit == OFF else args.rolling_limit
        elif self.env.interactive:
            console.print(
                "\n[bold]Rolling window[/] (optional): the monthly budget only fires once the"
                " month's spend reaches it. A rolling cap such as 'no more than 5 in any 24"
                " hours' catches a burst early in the month."
            )
            if self.env.prompter.confirm(
                "Also cap spend over a rolling window?", limit is not None
            ):
                suggestion = limit if limit is not None else max(round(budget / 10, 2), 0.01)
                limit = self.ask_text(f"Rolling limit ({currency}):", suggestion, parse_amount)
            else:
                limit = None
        if limit is not None:
            if args.rolling_hours is not None:
                hours = args.rolling_hours
            elif self.env.interactive:
                hours = self.ask_text("Rolling window length (hours):", hours, parse_hours)
        return limit, hours

    def ask_api_calls(self, prefill: dict[str, Any], action: str) -> tuple[int | None, float, str]:
        args, prompter = self.args, self.env.prompter
        limit: int | None = prefill.get("api_calls_limit")
        hours: float = prefill.get("api_calls_window_hours", DEFAULTS["api_calls_window_hours"])
        kind: str = prefill.get("api_calls_action", DEFAULTS["api_calls_action"])
        if args.api_calls_limit is not None:
            limit = None if args.api_calls_limit == OFF else args.api_calls_limit
        elif self.env.interactive:
            console.print(
                "\n[bold]API call guard[/] (optional): counts every Google API request made in"
                " the project, including services Defuse cannot price (Gemini API through AI"
                " Studio, Maps...). A leaked key or a runaway loop shows up here first."
                " Defuse's own calls count too: keep the limit well above normal traffic."
            )
            if prompter.confirm("Also cap the number of Google API calls?", limit is not None):
                limit = self.ask_text(
                    "Max API calls over the window:", limit or 100_000, parse_calls
                )
            else:
                limit = None
        if limit is None:
            return None, hours, kind
        if args.api_calls_window_hours is not None:
            hours = args.api_calls_window_hours
        elif self.env.interactive:
            hours = self.ask_text("API call window length (hours):", hours, parse_hours)
        if args.api_calls_action is not None:
            kind = args.api_calls_action
        elif self.env.interactive:
            choices = dict(GUARD_ACTIONS)
            choices["KILL"] = f"run the kill switch action ({action})"
            kind = prompter.select("When the API call limit is reached:", choices, kind)
        return limit, hours, kind

    def ask_unpriced(self, prefill: dict[str, Any], action: str) -> str:
        current: str = prefill.get("unpriced_action", DEFAULTS["unpriced_action"])
        if self.args.unpriced_action is not None:
            return str(self.args.unpriced_action)
        if not self.env.interactive or action == "NONE":
            return current  # with NONE, KILL only alerts too: nothing to choose
        console.print(
            "\n[bold]Usage Defuse cannot price[/]: a watched service is used, but no price in"
            " the catalog matches (a model or SKU Defuse does not know yet). It is left out of"
            " the estimate. KILL is the safe choice for a sandbox, but it also cuts legitimate"
            " usage that is simply not priced yet."
        )
        choices = {
            "ALERT": "e-mail once a month, keep running",
            "KILL": f"run the kill switch action ({action})",
        }
        return self.env.prompter.select("When Defuse sees usage it cannot price:", choices, current)

    def ask_channels(
        self, prefill: dict[str, Any], session: Session, project: str
    ) -> dict[str, list[str]]:
        """notification_channels: the question sets "all", the other kinds are kept."""
        channels: dict[str, list[str]] = dict(prefill.get("notification_channels", {}))
        current = channels.pop("all", [])
        if self.args.notification_channel is not None:
            flag = self.args.notification_channel
            current = [] if flag == OFF else [flag]
        elif self.env.interactive:
            current = self.pick_channel(session, project, current)
        return {"all": current, **channels} if current else channels

    def listed_channels(self, session: Session, project: str) -> dict[str, str]:
        """list_channels(), or {} (and a note) when it fails: listing is only a help."""
        try:
            return list_channels(session, project)
        except ApiError as exc:
            if exc.service_disabled:
                reason = "the Cloud Monitoring API is not enabled yet, the deploy enables it"
            else:
                reason = escape(exc.message)
            console.print(f"[dim]Could not list the notification channels ({reason}).[/]")
        except Exception as exc:
            console.print(f"[dim]Could not list the notification channels ({escape(str(exc))}).[/]")
        return {}

    def pick_channel(self, session: Session, project: str, current: list[str]) -> list[str]:
        """The channels for every alert: one listed, one typed, none, or the current ones."""
        console.print(
            "\n[bold]Notification channel[/] (recommended): e-mails get filtered or lost, and"
            " some Defuse alerts must not be missed (the kill switch acted, Defuse stopped"
            " watching). A channel just for Defuse, such as a dedicated Slack channel, gets"
            " every alert as well as the e-mails. Create it once in the console (Slack, Google"
            f" Chat, PagerDuty, webhook...), then pick it here:\n{channels_console(project)}"
        )
        listed = self.listed_channels(session, project)
        # The file may spell the project as an id where the API answers its number: the
        # same channel id is the same channel, and keeps the file's spelling.
        for name in current:
            same = [n for n in listed if channel_id(n) == channel_id(name)]
            if same and name not in listed:
                listed[name] = listed.pop(same[0])
        self.channel_labels.update(listed)

        typed, none = "Enter a channel name", "None (e-mail only)"
        options: dict[str, list[str]] = {}  # label shown -> channels
        descriptions: dict[str, str] = {}
        if len(current) > 1:
            label = f"Keep the current {len(current)} channels"
            options[label], descriptions[label] = current, ", ".join(current)
        elif current and current[0] not in listed:
            label = f"{current[0]} (current)"
            options[label], descriptions[label] = current, "set in deploy/terraform.tfvars"
        for name, shown in listed.items():
            # Two channels with the same display name and type: the id tells them apart.
            label = f"{shown} {channel_id(name)}" if shown in options else shown
            options[label], descriptions[label] = [name], name
        descriptions[typed] = "projects/PROJECT/notificationChannels/ID"
        descriptions[none] = "alerts go to the alert e-mails only"
        default = next((label for label, names in options.items() if names == current), none)
        picked = self.env.prompter.select(
            "Where else should Defuse alerts go?", descriptions, default
        )
        if picked == none:
            return []
        if picked != typed:
            return options[picked]
        suggestion = (
            current[0] if len(current) == 1 else f"projects/{project}/notificationChannels/"
        )
        name = parse_channel(
            self.env.prompter.text(
                "Channel name (projects/PROJECT/notificationChannels/ID):",
                suggestion,
                validator(parse_channel),
            )
        )
        return [name]

    def ask_ai_review(self, prefill: dict[str, Any]) -> bool:
        current: bool = prefill.get("ai_review_enabled", DEFAULTS["ai_review_enabled"])
        if self.args.ai_review is not None:
            return bool(self.args.ai_review == "on")
        if not self.env.interactive:
            return current
        console.print(
            "\n[bold]Gemini review[/] (optional): once a day, Gemini on Vertex AI (in this"
            " project) reads the last 8 days of usage and e-mails you if something looks wrong,"
            " even below the limits. Advice only: it never cuts billing. About a cent a day."
        )
        return self.env.prompter.confirm("Enable the daily Gemini review?", current)

    # Write and deploy --------------------------------------------------------------

    def write(self, text: str) -> None:
        path, backup = self.env.tfvars, self.env.backup
        if path.is_file():
            if path.read_text(errors="replace") == text:
                console.print(f"✔ {path.name} unchanged")
                return
            shutil.copy2(path, backup)
            console.print(f"Previous settings saved to deploy/{backup.name}")
        path.write_text(text)
        console.print(f"✔ Wrote deploy/{path.name}")

    def deploy(self, project: str) -> int:
        for command in tofu_commands(self.args.yes):
            console.rule(f"[dim]$ {' '.join(command)}[/]", align="left")
            code, _ = self.env.runner(command)
            if code != 0:
                console.print(
                    Panel(
                        "\n".join(f"• {line}" for line in FAILURE_HELP),
                        title=f"OpenTofu stopped (exit {code})",
                        border_style="red",
                    )
                )
                return code
        console.print(
            Panel(
                "\n".join(f"• {escape(line)}" for line in next_steps(project)),
                title="✔ Defuse is deployed",
                border_style="green",
            )
        )
        return 0


def channels_row(settings: Settings, labels: dict[str, str]) -> str:
    """The "all" channels by display name when known; other kinds only mentioned."""
    channels = settings.notification_channels
    shown = ", ".join(escape(labels.get(c, c)) for c in channels.get("all", []))
    if others := [kind for kind, names in channels.items() if kind != "all" and names]:
        return (shown or "[dim]e-mail only[/]") + f" (+ channels for {', '.join(others)})"
    return shown or "[dim]e-mail only[/]"


def summary(settings: Settings, billing: Billing, labels: dict[str, str] | None = None) -> Panel:
    currency = billing.currency or "(billing account currency)"

    def money(value: float) -> str:
        return f"{fmt_number(value)} {currency}"

    action_style = "bold red" if settings.action in {"SHUTDOWN", "DISABLE_BILLING"} else "bold"
    rows = [
        ("Project", f"[bold]{settings.project_id}[/]"),
        ("Billing account", f"{billing.account.removeprefix('billingAccounts/')} ({currency})"),
        ("Monthly budget", money(settings.monthly_budget)),
        (
            "When reached",
            f"[{action_style}]{settings.action}[/]: {ACTIONS[settings.action]}",
        ),
        ("Alerts to", escape(", ".join(settings.alert_emails))),
        ("Notification channel", channels_row(settings, labels or {})),
        ("Region", settings.region),
        (
            "Rolling window",
            f"{money(settings.rolling_limit)} over {fmt_number(settings.rolling_hours)} h"
            if settings.rolling_limit is not None
            else "[dim]off[/]",
        ),
        (
            "API call guard",
            f"{settings.api_calls_limit:,} calls over"
            f" {fmt_number(settings.api_calls_window_hours)} h:"
            f" {settings.api_calls_action} ({GUARD_ACTIONS[settings.api_calls_action]})"
            if settings.api_calls_limit is not None
            else "[dim]off[/]",
        ),
        (
            "Unpriced usage",
            f"{settings.unpriced_action} ({GUARD_ACTIONS[settings.unpriced_action]})",
        ),
        ("Gemini review", "daily" if settings.ai_review else "[dim]off[/]"),
        ("Cost of Defuse", "usually nothing, or a few cents a month"),
    ]
    table = Table.grid(padding=(0, 2))
    table.add_column(style="dim")
    table.add_column()
    for label, value in rows:
        table.add_row(label, value)
    return Panel(table, title="What will be deployed", title_align="left")


def banner() -> None:
    console.print(
        Panel(
            "[bold]Defuse[/] - a kill switch for Google Cloud projects\n"
            "[dim]Checks your login, enables 2 APIs, asks a few questions, writes"
            " deploy/terraform.tfvars and deploys with OpenTofu. Ctrl-C quits at any time.[/]",
            border_style="yellow",
        )
    )


def read_existing(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        return parse_tfvars(path.read_text(errors="replace"))
    except TfvarsError as exc:
        # Starting from scratch would silently drop guards set in this file.
        raise InstallError(
            f"Cannot read deploy/{path.name}: {escape(str(exc))}. Fix it, or move it away"
            " to start from scratch."
        ) from exc


def install(args: argparse.Namespace, env: Env) -> int:
    banner()
    existing = read_existing(env.tfvars)
    prefill = prefill_from(existing)
    if not env.interactive and (missing := missing_flags(args, prefill)):
        raise InstallError(
            "No terminal: run [bold]mise run install[/] in a terminal, or pass the answers as"
            f" flags. Missing: {', '.join(missing)} (see --help)."
        )
    installer = Installer(args, env)
    installer.check_tools()
    credentials, account = installer.login()
    project = installer.choose_project(credentials, prefill.get("project_id", ""))
    if not gcp.valid_project_id(project):
        raise InstallError(f"Not a valid project id: {escape(project)!r}.")
    installer.guard_project_switch(project)

    console.rule(f"Pre-flight on {project}", align="left")
    session = env.make_session(credentials, project)
    billing = installer.preflight(session, project)

    console.rule("Settings", align="left")
    kept = kept_from(existing, project)
    settings = installer.gather(project, prefill, kept, billing, account, session=session)
    console.print(summary(settings, billing, installer.channel_labels))
    installer.write(render_tfvars(tfvars_values(settings), billing.currency))
    if args.no_apply:
        console.print("Deploy it whenever you are ready: [bold]mise run deploy[/]")
        return 0
    if not installer.confirm("Deploy Defuse now with OpenTofu?"):
        console.print("Settings saved. Deploy later with [bold]mise run deploy[/].")
        return 0
    return installer.deploy(project)


# --- Main -----------------------------------------------------------------------------


def flag(parse: Callable[[str], Any], *, can_be_off: bool = False) -> Callable[[str], Any]:
    """An argparse type from a parse_* function; `off` turns an optional guard off."""

    def convert(text: str) -> Any:
        if can_be_off and text.strip().lower() in {OFF, "none", "null"}:
            return OFF
        try:
            return parse(text)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from None

    return convert


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Install or update Defuse on a Google Cloud project. Every flag answers"
        " one question; without a terminal, pass enough of them plus --yes."
    )
    add = parser.add_argument
    add("--project", type=flag(lambda v: v if gcp.valid_project_id(v) else _bad("project id", v)))
    add("--budget", type=flag(parse_amount), help="monthly budget, in the billing currency")
    add("--action", type=flag(parse_action), help="DISABLE_BILLING (default), SHUTDOWN or NONE")
    add("--emails", type=flag(parse_emails), help="1 to 5 alert addresses, comma-separated")
    add("--region", type=flag(parse_region), help="default us-central1")
    add("--rolling-limit", type=flag(parse_amount, can_be_off=True), help="amount, or off")
    add("--rolling-hours", type=flag(parse_hours), help="rolling window length (default 24)")
    add("--api-calls-limit", type=flag(parse_calls, can_be_off=True), help="calls, or off")
    add("--api-calls-window-hours", type=flag(parse_hours), help="default 1")
    add("--api-calls-action", type=flag(parse_guard_action), help="ALERT (default) or KILL")
    add("--unpriced-action", type=flag(parse_guard_action), help="ALERT (default) or KILL")
    add(
        "--notification-channel",
        type=flag(parse_channel, can_be_off=True),
        help="projects/P/notificationChannels/ID getting every alert, or off (e-mail only)",
    )
    add("--ai-review", choices=["on", "off"], help="daily review by Gemini (default off)")
    add("--yes", "-y", action="store_true", help="skip confirmations (and OpenTofu's)")
    add("--no-apply", action="store_true", help="only write deploy/terraform.tfvars")
    return parser.parse_args(argv)


def _bad(what: str, value: str) -> NoReturn:
    raise ValueError(f"Not a valid {what}: {value!r}.")


def main(argv: list[str] | None = None, env: Env | None = None) -> int:
    args = parse_args(argv)
    if env is None:
        env = Env(QuestionaryPrompter(), sys.stdin.isatty() and sys.stdout.isatty())
    try:
        return install(args, env)
    except InstallError as exc:
        console.print(Panel(str(exc), title="Stopped", border_style="red"))
        return 1
    except KeyboardInterrupt:
        console.print("\nCancelled.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
