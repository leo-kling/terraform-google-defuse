"""deploy/terraform.tfvars: the variables the installer writes, and the file format.

parse_tfvars() reads the subset of HCL a tfvars file needs (strings, numbers,
true/false/null, lists and maps of them); render_tfvars() writes it back with a comment
above each group of variables. No question, no prompt: those live in install.py.
"""

import json
import re
import textwrap
from typing import Any

ACTIONS = {
    "DISABLE_BILLING": "unlinks the billing account: paid resources stop, data is usually kept",
    "SHUTDOWN": "unlinks billing, then DELETES the project (it can be restored for 30 days)",
    "NONE": "alert only: e-mails, never cuts anything",
}

# Every variable of deploy/variables.tf, in the order the installer writes them. Values
# equal to these defaults are left out of the file, so it only says what differs.
VARIABLES = (
    "project_id",
    "monthly_budget",
    "action",
    "alert_emails",
    "notification_channels",
    "region",
    "billing_account",
    "anti_burst_enabled",
    "anti_burst_monthly_percent",
    "anti_burst_rolling_limit",
    "anti_burst_rolling_hours",
    "api_calls_limit",
    "api_calls_window_hours",
    "api_calls_action",
    "unpriced_action",
    "update_check_enabled",
)
REQUIRED = ("project_id", "monthly_budget", "alert_emails")
DEFAULTS: dict[str, Any] = {
    "action": "DISABLE_BILLING",
    "notification_channels": {},
    "region": "us-central1",
    "billing_account": None,
    "anti_burst_enabled": True,
    "anti_burst_monthly_percent": 100,
    "anti_burst_rolling_limit": None,
    "anti_burst_rolling_hours": 24,
    "api_calls_limit": None,
    "api_calls_window_hours": 1,
    "api_calls_action": "ALERT",
    "unpriced_action": "ALERT",
    "update_check_enabled": True,
}
HEADER = """\
# Defuse settings, written by `mise run install`. Re-run it to change them, or edit
# this file and run `mise run deploy`. Variables left out keep their default
# (deploy/variables.tf)."""


# --- Parse ----------------------------------------------------------------------------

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


# --- Render ---------------------------------------------------------------------------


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
            ("anti_burst_monthly_percent",),
            "Monthly window: act when the estimate for the billing month to date reaches"
            " this % of monthly_budget (null: off, e.g. rolling window only).",
        ),
        (
            ("anti_burst_rolling_limit", "anti_burst_rolling_hours"),
            "Rolling window: also act when the estimated spend over the last"
            " anti_burst_rolling_hours reaches this amount.",
        ),
        (
            ("api_calls_limit", "api_calls_window_hours", "api_calls_action"),
            "API call guard: successful Google API requests made in the project over the"
            " last api_calls_window_hours, every service included (even the ones Defuse cannot"
            " price, like the Gemini API or Maps). ALERT e-mails, KILL runs the action.",
        ),
        (
            ("unpriced_action",),
            "Usage Defuse cannot price (no catalog SKU matches it, so it is not in the"
            " estimate): ALERT e-mails once a month, KILL runs the action.",
        ),
        (
            ("update_check_enabled",),
            "Once a day, read the latest release number on GitHub and e-mail when a newer"
            " Defuse is out (nothing is sent or installed).",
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
