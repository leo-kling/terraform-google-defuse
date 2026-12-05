"""tools/install.py: pure helpers, then whole runs with fake Google, prompts and commands."""

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import gcp
import install
import tfvars
from gcp import ApiError
from tests.conftest import FakeResponse

PROJECT = "my-sandbox-123"
ACCOUNT = "me@example.com"
SU = f"https://serviceusage.googleapis.com/v1/projects/{PROJECT}"
BILLING_INFO = f"https://cloudbilling.googleapis.com/v1/projects/{PROJECT}/billingInfo"
BILLING_ACCOUNT = "https://cloudbilling.googleapis.com/v1/billingAccounts/0123AB-4567CD-89EF01"
CHANNELS = f"https://monitoring.googleapis.com/v3/projects/{PROJECT}/notificationChannels"
SLACK = f"projects/{PROJECT}/notificationChannels/111"
CHAT = f"projects/{PROJECT}/notificationChannels/222"
DEFUSE_EMAIL = f"projects/{PROJECT}/notificationChannels/999"
LISTED_CHANNELS = [
    {"name": SLACK, "type": "slack", "displayName": "Defuse alerts"},
    {"name": CHAT, "type": "google_chat", "displayName": "Ops room"},
    # Defuse's own e-mail channel: not offered, it already gets everything.
    {
        "name": DEFUSE_EMAIL,
        "type": "email",
        "displayName": "Defuse - me@example.com",
        "userLabels": {"app": "defuse"},
    },
]


@pytest.fixture(autouse=True)
def wide_console(monkeypatch: pytest.MonkeyPatch) -> None:
    """Panels would wrap the messages the tests look for."""
    monkeypatch.setattr(gcp.console, "width", 300)


# --- Fakes ------------------------------------------------------------------------------


class FakeGoogle:
    """Service Usage + Cloud Billing + Resource Manager + Monitoring channels, in memory."""

    def __init__(
        self,
        enabled: set[str] | None = None,
        billing_enabled: bool = True,
        polls_before_done: int = 1,
        currency: FakeResponse | None = None,
        channels: FakeResponse | None = None,
    ) -> None:
        self.enabled = set() if enabled is None else enabled
        self.billing_enabled = billing_enabled
        self.polls_left = polls_before_done
        self.currency = currency or FakeResponse(200, {"currencyCode": "EUR"})
        self.channels = channels or FakeResponse(200, {"notificationChannels": LISTED_CHANNELS})
        self.calls: list[tuple[str, str, Any]] = []
        self.sessions: list[str | None] = []

    def session(self, _credentials: Any, quota_project: str | None) -> FakeGoogle:
        self.sessions.append(quota_project)
        return self

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:  # noqa: PLR0911
        self.calls.append((method, url, kwargs.get("json")))
        if url.startswith(f"{SU}/services/") and method == "GET":
            api = url.rsplit("/", 1)[1]
            return FakeResponse(200, {"state": "ENABLED" if api in self.enabled else "DISABLED"})
        if url == f"{SU}/services:batchEnable":
            self.enabled |= set(kwargs["json"]["serviceIds"])
            return FakeResponse(200, {"name": "operations/acf.p2-1", "done": False})
        if url.endswith("operations/acf.p2-1"):
            self.polls_left -= 1
            return FakeResponse(200, {"name": "operations/acf.p2-1", "done": self.polls_left <= 0})
        if url == BILLING_INFO:
            account = "billingAccounts/0123AB-4567CD-89EF01" if self.billing_enabled else ""
            return FakeResponse(
                200, {"billingEnabled": self.billing_enabled, "billingAccountName": account}
            )
        if url == BILLING_ACCOUNT:
            return self.currency
        if url == CHANNELS and method == "GET":
            return self.channels
        if url.endswith("/v3/projects:search"):
            return FakeResponse(200, {"projects": [{"projectId": PROJECT, "displayName": "Box"}]})
        return FakeResponse(404, {"error": {"message": f"no fake for {url}"}})

    def urls(self, method: str = "") -> list[str]:
        return [url for m, url, _ in self.calls if not method or m == method]


class FakeCredentials:
    account = ACCOUNT


class FakeRunner:
    def __init__(self, codes: dict[str, int] | None = None, account: str = ACCOUNT) -> None:
        self.codes = codes or {}
        self.account = account
        self.commands: list[list[str]] = []
        self.failures: dict[str, list[tuple[int, str]]] = {}

    def __call__(self, command: list[str], *, capture: bool = False) -> tuple[int, str]:
        self.commands.append(command)
        if command[:3] == ["gcloud", "config", "get-value"]:
            return 0, self.account + "\n"
        if command[:3] == ["gcloud", "auth", "login"]:
            self.account = ACCOUNT
        key = " ".join(command[:3])
        if self.failures.get(key):  # (code, stderr) results, used up in order
            return self.failures[key].pop(0)
        return self.codes.get(key, 0), ""

    def ran(self, prefix: str) -> list[list[str]]:
        return [c for c in self.commands if " ".join(c).startswith(prefix)]


class FakePrompter:
    """Answers in order; each answer is checked against the question's kind."""

    def __init__(self, *answers: tuple[str, Any]) -> None:
        self.answers = list(answers)
        self.asked: list[tuple[str, str, Any]] = []

    def next(self, kind: str, message: str, default: Any) -> Any:
        self.asked.append((kind, message, default))
        assert self.answers, f"unexpected {kind}: {message}"
        expected, answer = self.answers.pop(0)
        assert expected == kind, f"expected a {expected}, got {kind}: {message}"
        return answer

    def text(self, message: str, default: str, validate: install.Validate) -> str:
        answer = self.next("text", message, default)
        value = default if answer is None else str(answer)
        assert validate(value) is True, f"{message} rejected {value!r}"
        return value

    def select(self, message: str, choices: dict[str, str], default: str) -> str:
        answer = self.next("select", message, default)
        value = default if answer is None else str(answer)
        assert value in choices
        return value

    def confirm(self, message: str, default: bool) -> bool:
        answer = self.next("confirm", message, default)
        return default if answer is None else bool(answer)

    def autocomplete(
        self, message: str, choices: dict[str, str], default: str, validate: install.Validate
    ) -> str:
        answer = self.next("autocomplete", message, default)
        value = default if answer is None else str(answer)
        assert validate(value) is True
        return value


def make_env(
    tmp_path: Path,
    google: FakeGoogle | None = None,
    runner: FakeRunner | None = None,
    prompter: FakePrompter | None = None,
    *,
    interactive: bool = False,
    credentials: Any = None,
    which: Callable[[str], str | None] = lambda tool: f"/usr/bin/{tool}",
) -> install.Env:
    google = google or FakeGoogle()
    creds = FakeCredentials() if credentials is None else credentials
    return install.Env(
        prompter=prompter or FakePrompter(),
        interactive=interactive,
        runner=runner or FakeRunner(),
        which=which,
        load_credentials=lambda: (creds, "") if creds else (None, "expired"),
        make_session=google.session,
        sleep=lambda _s: None,
        tfvars=tmp_path / "terraform.tfvars",
    )


def all_flags(*extra: str) -> list[str]:
    return [
        "--project",
        PROJECT,
        "--budget",
        "50",
        "--emails",
        "a@example.com, b@example.com",
        "--yes",
        *extra,
    ]


# --- tfvars values (the file format itself: test_tfvars.py) -----------------------------


def full_settings(**overrides: Any) -> install.Settings:
    settings = install.Settings(
        project_id=PROJECT,
        monthly_budget=12.5,
        alert_emails=["a@example.com", "b@example.com"],
        action="SHUTDOWN",
        region="europe-west1",
        rolling_limit=5,
        rolling_hours=12,
        api_calls_limit=100_000,
        api_calls_window_hours=2,
        api_calls_action="KILL",
        unpriced_action="KILL",
        notification_channels={"all": [SLACK], "silence": [CHAT]},
        kept={
            "billing_account": "0123AB-4567CD-89EF01",
            "anti_burst_enabled": False,
            "anti_burst_monthly_percent": None,
            "update_check_enabled": False,
            "x": 1,
        },
    )
    for key, value in overrides.items():
        setattr(settings, key, value)
    return settings


def test_every_variable_is_written_in_order_and_read_back() -> None:
    values = install.tfvars_values(full_settings())
    assert list(values) == [*tfvars.VARIABLES, "x"]
    assert tfvars.parse_tfvars(tfvars.render_tfvars(values, "EUR")) == values


def test_notification_channel_maps_are_written_back() -> None:
    channels = {
        "all": ["projects/p/notificationChannels/1"],
        "kill_switch": ["projects/p/notificationChannels/2", "projects/p/notificationChannels/3"],
    }
    settings = full_settings(notification_channels=channels)
    rendered = tfvars.render_tfvars(install.tfvars_values(settings), "EUR")
    assert tfvars.parse_tfvars(rendered)["notification_channels"] == channels


def test_defaults_are_left_out() -> None:
    settings = install.Settings(PROJECT, 50, ["a@example.com"])
    values = install.tfvars_values(settings)
    assert values == {
        "project_id": PROJECT,
        "monthly_budget": 50,
        "alert_emails": ["a@example.com"],
    }
    text = tfvars.render_tfvars(values)
    assert "action =" not in text
    assert tfvars.parse_tfvars(text) == values


def test_window_settings_need_their_limit() -> None:
    values = install.tfvars_values(full_settings(rolling_limit=None, api_calls_limit=None, kept={}))
    assert not any(k.startswith(("anti_burst", "api_calls")) for k in values)


def variables_of(path: Path) -> dict[str, str]:
    """A variables.tf: variable name -> its block."""
    text = path.read_text()
    names = re.findall(r'^variable "(\w+)" \{', text, re.MULTILINE)
    blocks = re.split(r'^variable "\w+" \{', text, flags=re.MULTILINE)[1:]
    return dict(zip(names, blocks, strict=True))


def module_variables() -> dict[str, str]:
    return variables_of(gcp.ROOT / "variables.tf")


def default_of(block: str) -> Any:
    found = re.search(r"^\s*default\s*=\s*(.+)$", block, re.MULTILINE)
    assert found, "no default"
    return tfvars.parse_tfvars(f"x = {found[1]}")["x"]


def test_defaults_match_the_module() -> None:
    """The installer leaves out what equals a default: a drift would change settings."""
    variables = module_variables()
    for name, default in tfvars.DEFAULTS.items():
        assert default_of(variables[name]) == default, name
    for name in tfvars.REQUIRED:
        assert "default" not in variables[name], name
    assert set(tfvars.VARIABLES) <= set(variables)


def test_variables_match_deploy() -> None:
    """deploy/variables.tf is what the file feeds: same variables, same defaults."""
    variables = variables_of(gcp.ROOT / "deploy" / "variables.tf")
    assert set(variables) == set(tfvars.VARIABLES)
    for name in tfvars.REQUIRED:
        assert not re.search(r"^\s*default\s*=", variables[name], re.MULTILINE), name
    for name, default in tfvars.DEFAULTS.items():
        assert default_of(variables[name]) == default, name


def test_max_hours_matches_the_module() -> None:
    variables = module_variables()
    for name in ("anti_burst_rolling_hours", "api_calls_window_hours"):
        bounds = re.findall(rf"var\.{name}\s*(>=|<=)\s*(\d+)", variables[name])
        assert sorted(bounds) == [("<=", str(install.MAX_HOURS)), (">=", "1")], name


def test_min_budget_matches_the_module() -> None:
    block = module_variables()["monthly_budget"]
    assert f"var.monthly_budget >= {install.MIN_BUDGET}" in block


def test_kept_from_drops_another_projects_billing_account() -> None:
    existing = {
        "project_id": "old-project-1",
        "billing_account": "0123AB-4567CD-89EF01",
        "anti_burst_enabled": False,
        "anti_burst_monthly_percent": None,
        "update_check_enabled": False,
        "monthly_budget": 5,
        "custom": "x",
        "ai_review_enabled": True,  # removed from the product: not written back
        "ai_review_model": "gemini-x",
    }
    assert install.kept_from(existing, "old-project-1") == {
        "billing_account": "0123AB-4567CD-89EF01",
        "anti_burst_enabled": False,
        "anti_burst_monthly_percent": None,
        "update_check_enabled": False,
        "custom": "x",
    }
    assert "billing_account" not in install.kept_from(existing, PROJECT)


# --- Answers ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("50", 50.0),
        (" 12,5 ", 12.5),
        ("12,50", 12.5),
        ("1_000", 1000.0),
        ("1 000", 1000.0),
        ("1 000,5", 1000.5),
        ("0.01", 0.01),
        ("1000", 1000.0),
        ("12.5", 12.5),
        ("0.5", 0.5),
        ("1.25", 1.25),
        ("1.0", 1.0),
        ("1.0000", 1.0),  # four digits: not a thousands group
        ("0.125", 0.125),  # nothing before the dot: a decimal
        (".125", 0.125),
        (1.125, 1.125),  # a number from terraform.tfvars, not text
        (1000, 1000.0),
    ],
)
def test_parse_amount(text: str | float, expected: float) -> None:
    assert install.parse_amount(text) == expected


@pytest.mark.parametrize("text", ["0", "-3", "abc", "nan", "inf", "1,2,3", "1,2345", "1.2.3"])
def test_parse_amount_rejects(text: str) -> None:
    with pytest.raises(ValueError, match=r"number|greater"):
        install.parse_amount(text)


@pytest.mark.parametrize("text", ["1,000", "12,500", " 1,000 ", "1,000.50", "1,000,000"])
def test_parse_amount_refuses_a_comma_before_3_digits(text: str) -> None:
    """Thousands separator or decimal comma? Read as 1, a 1,000 budget would fire at 1."""
    with pytest.raises(ValueError, match=r"Ambiguous amount.*1000.*1\.5"):
        install.parse_amount(text)
    with pytest.raises(SystemExit):
        install.parse_args(["--budget", text])


@pytest.mark.parametrize("text", ["1.000", "10.000", " 1.000 ", "1.000.000", "1.000,5"])
def test_parse_amount_refuses_a_dot_before_3_digits(text: str) -> None:
    """In many locales 1.000 is a thousand: read as 1, the kill switch would fire at 1."""
    with pytest.raises(ValueError, match=r"Ambiguous amount.*1000.*1\.0"):
        install.parse_amount(text)
    with pytest.raises(SystemExit):
        install.parse_args(["--budget", text])
    with pytest.raises(SystemExit):
        install.parse_args(["--rolling-limit", text])


def test_budget_below_a_cent_is_refused() -> None:
    assert install.parse_budget("0.01") == 0.01
    assert install.parse_budget(50) == 50
    for text in ("0.001", "0.009", "0.0099"):
        with pytest.raises(ValueError, match=r"at least 0\.01"):
            install.parse_budget(text)
        with pytest.raises(SystemExit):
            install.parse_args(["--budget", text])
    assert install.parse_amount("0.001") == 0.001  # a rolling limit may be that small


def test_parse_emails() -> None:
    assert install.parse_emails("a@x.io; b@y.io  a@x.io") == ["a@x.io", "b@y.io"]
    with pytest.raises(ValueError, match="Not an e-mail"):
        install.parse_emails("a@x.io, nope")
    with pytest.raises(ValueError, match="1 to 5"):
        install.parse_emails("")
    with pytest.raises(ValueError, match="1 to 5"):
        install.parse_emails(",".join(f"u{i}@x.io" for i in range(6)))


def test_other_parsers() -> None:
    assert install.parse_region(" Europe-West1 ") == "europe-west1"
    assert install.parse_calls("100,000") == install.parse_calls("100_000") == 100_000
    # A hand-edited `api_calls_limit = 100000.0` is still a whole number of calls.
    assert install.parse_calls(100000.0) == install.parse_calls("100000.00") == 100_000
    assert type(install.parse_calls(100000.0)) is int
    with pytest.raises(ValueError, match=r"Ambiguous number of calls.*100000"):
        install.parse_calls("100.000")
    assert install.parse_hours("24") == 24
    assert install.parse_action("shutdown") == "SHUTDOWN"
    assert install.parse_guard_action("kill") == "KILL"
    for parse, bad in [
        (install.parse_region, "europe"),
        (install.parse_calls, "1.5"),
        (install.parse_calls, "0"),
        (install.parse_calls, "0.0"),
        (install.parse_calls, "1e3"),
        (install.parse_calls, "-5"),
        (install.parse_hours, "0.5"),
        (install.parse_hours, "745"),
        (install.parse_action, "DELETE"),
        (install.parse_guard_action, "NONE"),
    ]:
        with pytest.raises(ValueError, match=r"Not a|Must be"):
            parse(bad)
    assert install.validator(install.parse_calls)("x") == (
        "Must be a whole number of calls greater than 0, not 'x'."
    )


def test_channel_parsers() -> None:
    assert install.parse_channel(f" {SLACK} ") == SLACK
    for bad in ["111", "projects/p/notificationChannels/", "projects/p/alertPolicies/1"]:
        with pytest.raises(ValueError, match="Not a channel name"):
            install.parse_channel(bad)
    # Kinds and names are kept as written (OpenTofu validates them); empty lists dropped.
    assert install.parse_channel_map({"all": [SLACK], "silence": [], "typo": ["x"]}) == {
        "all": [SLACK],
        "typo": ["x"],
    }
    malformed: list[Any] = [[SLACK], {"all": SLACK}, {"all": [1]}]
    for value in malformed:
        with pytest.raises(ValueError, match="kind to a list"):
            install.parse_channel_map(value)


def test_prefill_reads_valid_values_and_names_the_invalid_ones() -> None:
    existing = {
        "project_id": PROJECT,
        "monthly_budget": 5,
        "action": "EXPLODE",
        "alert_emails": ["a@example.com"],
        "region": "nowhere",
        "anti_burst_rolling_limit": None,  # null: not set
        "anti_burst_rolling_hours": 1.125,
        "api_calls_limit": 100000.0,
        "api_calls_window_hours": True,
        "unpriced_action": "kill",
    }
    found, invalid = install.prefill_from(existing)
    assert found == {
        "project_id": PROJECT,
        "monthly_budget": 5.0,
        "alert_emails": ["a@example.com"],
        "anti_burst_rolling_hours": 1.125,
        "api_calls_limit": 100_000,
        "unpriced_action": "KILL",
    }
    assert invalid == {
        "action": 'action = "EXPLODE": Must be one of DISABLE_BILLING, SHUTDOWN, NONE,'
        " not 'EXPLODE'.",
        "region": "region = \"nowhere\": Not a region: 'nowhere' (e.g. us-central1, europe-west1).",
        "api_calls_window_hours": "api_calls_window_hours = true: Must not be true or false.",
    }


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("project_id", "Bad_Project"),
        ("monthly_budget", 0.001),
        ("monthly_budget", "fifty"),
        ("alert_emails", "a@example.com"),
        ("alert_emails", ["nope"]),
        ("anti_burst_rolling_limit", -1),
        ("anti_burst_rolling_hours", 0),
        ("api_calls_limit", 100.5),
        ("api_calls_limit", "lots"),
        ("api_calls_action", "NONE"),
        ("unpriced_action", False),
        ("notification_channels", ["projects/p/notificationChannels/1"]),
    ],
)
def test_prefill_never_drops_an_invalid_value_silently(name: str, value: Any) -> None:
    found, invalid = install.prefill_from({name: value})
    assert name not in found
    assert invalid[name].startswith(f"{name} = {tfvars.hcl(value)}: ")


def test_flags_parse_and_off() -> None:
    args = install.parse_args(
        ["--rolling-limit", "off", "--api-calls-limit", "100,000", "--action", "none"]
    )
    assert (args.rolling_limit, args.api_calls_limit, args.action) == (install.OFF, 100_000, "NONE")
    assert install.parse_args(["--notification-channel", SLACK]).notification_channel == SLACK
    assert install.parse_args(["--notification-channel", "OFF"]).notification_channel == install.OFF
    with pytest.raises(SystemExit):
        install.parse_args(["--notification-channel", "my-slack"])
    with pytest.raises(SystemExit):
        install.parse_args(["--project", "Bad_Project"])
    with pytest.raises(SystemExit):
        install.parse_args(["--budget", "off"])


def test_missing_flags() -> None:
    assert install.missing_flags(install.parse_args([]), {}) == ["--project", "--budget", "--yes"]
    prefill = {"project_id": PROJECT, "monthly_budget": 5.0}
    assert install.missing_flags(install.parse_args(["-y"]), prefill) == []


def live_state(project: str) -> str:
    instance = {"attributes": {"project": project, "name": "defuse-kill-switch"}}
    return json.dumps({"resources": [{"type": "x", "instances": [instance]}]})


def test_state_project() -> None:
    assert install.state_project(live_state("old-project-1")) == "old-project-1"
    assert install.state_project(json.dumps({"resources": []})) == ""
    assert install.state_project(json.dumps({"resources": [{"instances": [{}]}]})) == ""
    assert install.state_project("not json") == ""


# --- Google Cloud calls ---------------------------------------------------------------------


def test_preflight_api_calls_skip_enabled_apis() -> None:
    google = FakeGoogle(enabled={"cloudresourcemanager.googleapis.com"})
    states = install.service_states(google, PROJECT, install.BOOTSTRAP_APIS)
    assert install.apis_to_enable(states) == ["cloudbilling.googleapis.com"]
    assert google.urls() == [f"{SU}/services/{api}" for api in install.BOOTSTRAP_APIS]
    assert install.apis_to_enable({}) == list(install.BOOTSTRAP_APIS)


def test_enable_apis_polls_the_operation() -> None:
    google = FakeGoogle(polls_before_done=3)
    sleeps: list[float] = []
    install.enable_apis(google, PROJECT, ["cloudbilling.googleapis.com"], sleeps.append)
    assert google.calls[0] == (
        "POST",
        f"{SU}/services:batchEnable",
        {"serviceIds": ["cloudbilling.googleapis.com"]},
    )
    assert google.urls("GET") == ["https://serviceusage.googleapis.com/v1/operations/acf.p2-1"] * 3
    assert len(sleeps) == 3


def test_enable_apis_times_out_and_reports_errors() -> None:
    with pytest.raises(install.InstallError, match="still runs"):
        install.enable_apis(FakeGoogle(polls_before_done=1000), PROJECT, ["x"], lambda _s: None)

    class Failing(FakeGoogle):
        def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
            body = {"name": "operations/1", "done": True, "error": {"message": "no [perm]"}}
            return FakeResponse(200, body)

    with pytest.raises(install.InstallError, match="failed: no"):
        install.enable_apis(Failing(), PROJECT, ["x"], lambda _s: None)


def test_list_channels_pages_and_skips_defuses_own() -> None:
    class Paged(FakeGoogle):
        def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
            self.calls.append((method, url, kwargs.get("params")))
            if (kwargs.get("params") or {}).get("pageToken") == "next":
                return FakeResponse(200, {"notificationChannels": LISTED_CHANNELS[1:]})
            body = {"notificationChannels": LISTED_CHANNELS[:1], "nextPageToken": "next"}
            return FakeResponse(200, body)

    google = Paged()
    assert install.list_channels(google, PROJECT) == {
        SLACK: "Defuse alerts (slack)",
        CHAT: "Ops room (google_chat)",
    }
    assert google.urls() == [CHANNELS, CHANNELS]
    assert install.list_channels(FakeGoogle(channels=FakeResponse(200, {})), PROJECT) == {}


def disabled_error() -> ApiError:
    body = {
        "error": {
            "message": "Cloud Billing API has not been used in project 1 before",
            "status": "PERMISSION_DENIED",
            "details": [{"reason": "SERVICE_DISABLED"}],
        }
    }
    return ApiError.parse(403, json.dumps(body))


def test_retry_propagation_waits_for_freshly_enabled_apis() -> None:
    attempts: list[int] = []

    def flaky() -> str:
        attempts.append(1)
        if len(attempts) < 3:
            raise disabled_error()
        return "ok"

    assert install.retry_propagation(flaky, lambda _s: None) == "ok"

    def denied() -> str:
        raise ApiError(403, "denied", {"PERMISSION_DENIED"})

    with pytest.raises(ApiError):
        install.retry_propagation(denied, lambda _s: pytest.fail("no retry on a real 403"))


def test_wait_for_new_project_retries_until_it_can_be_used() -> None:
    # The real answer, minutes after `gcloud projects create`, even for its owner.
    not_ready = ApiError(
        403,
        "Caller does not have required permission to use project p. Grant the caller the"
        " roles/serviceusage.serviceUsageConsumer role",
        {"PERMISSION_DENIED"},
    )
    attempts: list[int] = []

    def fresh() -> str:
        attempts.append(1)
        if len(attempts) < 4:
            raise not_ready
        return "ok"

    assert install.wait_for_new_project(fresh, lambda _s: None) == "ok"
    assert ApiError(403, "x", {"USER_PROJECT_DENIED"}).project_not_ready

    def denied() -> str:
        raise ApiError(403, "denied", {"PERMISSION_DENIED"})

    with pytest.raises(ApiError):
        install.wait_for_new_project(denied, lambda _s: pytest.fail("no retry on a real 403"))

    sleeps: list[float] = []
    with pytest.raises(ApiError):
        install.wait_for_new_project(lambda: (_ for _ in ()).throw(not_ready), sleeps.append)
    assert sum(sleeps) == 180  # then the permission is really missing


def test_explain() -> None:
    assert "gcloud services enable cloudbilling.googleapis.com --project p" in install.explain(
        disabled_error(), "p"
    )
    assert "Owner on p" in install.explain(ApiError(403, "denied", set()), "p")
    assert "Check the project id" in install.explain(ApiError(404, "gone", set()), "p")
    assert install.explain(ApiError(500, "[x]", set()), "p") == "HTTP 500: \\[x]"


# --- Whole runs ------------------------------------------------------------------------------


def test_scripted_run_enables_apis_writes_tfvars_and_deploys(tmp_path: Path) -> None:
    google, runner = FakeGoogle(), FakeRunner()
    env = make_env(tmp_path, google, runner)
    argv = all_flags(
        "--region",
        "europe-west1",
        "--rolling-limit",
        "5",
        "--api-calls-limit",
        "1e3",
    )
    with pytest.raises(SystemExit):  # 1e3 is not a whole number of calls
        install.main(argv, env)
    argv[-1] = "1000"
    assert install.main(argv, env) == 0

    assert google.sessions == [PROJECT]  # every Google call billed to the chosen project
    assert google.calls[2] == (
        "POST",
        f"{SU}/services:batchEnable",
        {"serviceIds": list(install.BOOTSTRAP_APIS)},
    )
    assert BILLING_INFO in google.urls()
    assert BILLING_ACCOUNT in google.urls()
    assert tfvars.parse_tfvars(env.tfvars.read_text()) == {
        "project_id": PROJECT,
        "monthly_budget": 50,
        "alert_emails": ["a@example.com", "b@example.com"],
        "region": "europe-west1",
        "anti_burst_rolling_limit": 5,
        "anti_burst_rolling_hours": 24,
        "api_calls_limit": 1000,
        "api_calls_window_hours": 1,
        "api_calls_action": "ALERT",
    }
    assert "(EUR)" in env.tfvars.read_text()
    assert runner.ran("tofu") == gcp.tofu_commands(yes=True)
    assert not runner.ran("gcloud auth")


def test_without_a_terminal_and_flags_it_stops_before_any_call(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    google, runner = FakeGoogle(), FakeRunner()
    assert install.main([], make_env(tmp_path, google, runner)) == 1
    out = capsys.readouterr().out
    assert "run mise run setup in a terminal" in out
    assert "--project, --budget, --yes" in out
    assert google.calls == []
    assert runner.commands == []


def test_rerun_without_flags_reuses_the_existing_tfvars(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    google = FakeGoogle(enabled=set(install.BOOTSTRAP_APIS))
    env = make_env(tmp_path, google)
    previous = (
        f'project_id = "{PROJECT}"\nmonthly_budget = 5\naction = "NONE"\n'
        'alert_emails = ["old@example.com"]\nanti_burst_rolling_limit = 1\n'
        'billing_account = "0123AB-4567CD-89EF01"\nai_review_enabled = true\n'
    )
    env.tfvars.write_text(previous)
    assert install.main(["--yes", "--no-apply", "--budget", "8"], env) == 0
    assert env.backup.read_text() == previous
    assert tfvars.parse_tfvars(env.tfvars.read_text()) == {
        "project_id": PROJECT,
        "monthly_budget": 8,
        "action": "NONE",
        "alert_emails": ["old@example.com"],
        "billing_account": "0123AB-4567CD-89EF01",
        "anti_burst_rolling_limit": 1,
        "anti_burst_rolling_hours": 24,
    }
    assert not any("batchEnable" in url for url in google.urls())
    # The Gemini review was removed: its variable leaves the file, and it is said.
    assert "No longer a setting" in capsys.readouterr().out

    # Same answers again: the file is left alone.
    env.backup.unlink()
    assert install.main(["--yes", "--no-apply", "--budget", "8"], env) == 0
    assert not env.backup.exists()


def test_emails_default_to_the_logged_in_account(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    assert install.main(["--project", PROJECT, "--budget", "3", "-y", "--no-apply"], env) == 0
    assert tfvars.parse_tfvars(env.tfvars.read_text())["alert_emails"] == [ACCOUNT]


def test_missing_tools(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env = make_env(tmp_path, which=lambda tool: None if tool == "tofu" else tool)
    assert install.main(all_flags(), env) == 1
    assert "Not found on PATH: tofu" in capsys.readouterr().out


def test_no_billing_stops_with_an_explanation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = make_env(tmp_path, FakeGoogle(billing_enabled=False))
    assert install.main(all_flags(), env) == 1
    out = capsys.readouterr().out
    assert "Billing is not enabled" in out
    assert f"gcloud billing projects link {PROJECT}" in out
    assert not env.tfvars.exists()


def test_unknown_currency_still_installs(tmp_path: Path) -> None:
    google = FakeGoogle(currency=FakeResponse(403, {"error": {"message": "denied"}}))
    env = make_env(tmp_path, google)
    assert install.main(all_flags("--no-apply"), env) == 0
    assert "currency (EUR)" not in env.tfvars.read_text()


def test_not_logged_in_without_a_terminal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = FakeRunner(account="")
    assert install.main(all_flags(), make_env(tmp_path, runner=runner, credentials=False)) == 1
    assert "mise run login" in capsys.readouterr().out
    assert not runner.ran("gcloud auth")


def test_tofu_failure_returns_its_code(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runner = FakeRunner(codes={"tofu -chdir=deploy apply": 1})
    assert install.main(all_flags(), make_env(tmp_path, runner=runner)) == 1
    out = capsys.readouterr().out
    assert "OpenTofu stopped (exit 1)" in out
    assert "Wait a minute" in out


EVENTARC_403 = (
    "Error: Error creating function: googleapi: Error 403: Validation failed for trigger"
    " projects/p/locations/us-central1/triggers/defuse-kill-switch-1: Caller does not have"
    " required permission to use project p."
)


def test_apply_again_while_eventarc_is_not_ready(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Measured: Eventarc refused a new project's trigger for more than 12 minutes."""
    runner = FakeRunner()
    runner.failures["tofu -chdir=deploy apply"] = [(1, EVENTARC_403), (1, EVENTARC_403)]
    assert install.main(all_flags(), make_env(tmp_path, runner=runner)) == 0
    assert len(runner.ran("tofu -chdir=deploy apply")) == 3
    out = capsys.readouterr().out
    assert "still setting up Eventarc" in out
    assert "(2/10)" in out
    assert "Defuse is deployed" in out


def test_other_apply_errors_and_endless_refusals_are_not_retried_forever(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = FakeRunner()
    runner.failures["tofu -chdir=deploy apply"] = [(1, "Error: quota exceeded")]
    assert install.main(all_flags(), make_env(tmp_path, runner=runner)) == 1
    assert len(runner.ran("tofu -chdir=deploy apply")) == 1
    runner = FakeRunner()
    runner.failures["tofu -chdir=deploy apply"] = [(1, EVENTARC_403)] * 20
    assert install.main(all_flags(), make_env(tmp_path, runner=runner)) == 1
    assert len(runner.ran("tofu -chdir=deploy apply")) == 1 + install.APPLY_RETRIES
    assert "OpenTofu stopped (exit 1)" in capsys.readouterr().out


def test_only_errors_that_mean_not_yet_are_retried() -> None:
    assert "Eventarc" in (install.not_ready(EVENTARC_403) or "")
    # As seen when installing again a minute after `mise run destroy`.
    held = (
        "Error: Error creating Database: googleapi: Error 400: Database ID 'defuse' is not"
        " available in project 'p'. Please retry in 17 seconds."
    )
    assert "Firestore" in (install.not_ready(held) or "")
    assert install.not_ready("Error 403: Permission denied on budget") is None


def test_interactive_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    google, runner = FakeGoogle(), FakeRunner(account="")
    prompter = FakePrompter(
        ("confirm", True),  # run gcloud auth login
        ("autocomplete", PROJECT),  # project
        ("confirm", True),  # enable the 2 APIs
        ("text", "20"),  # budget
        ("select", "SHUTDOWN"),
        ("text", "not-it"),  # wrong confirmation: choose again
        ("select", None),  # default is now DISABLE_BILLING
        ("text", None),  # e-mails: the account
        ("autocomplete", "europe-west9"),
        ("confirm", True),  # adjust advanced settings
        ("confirm", True),  # rolling window
        ("text", None),  # suggested limit: budget / 10
        ("text", "6"),  # hours
        ("confirm", True),  # API call guard
        ("text", None),  # 100000
        ("text", None),  # 1 hour
        ("select", "KILL"),
        ("select", None),  # unpriced usage: ALERT
        ("select", "Defuse alerts (slack)"),  # notification channel, listed
        ("confirm", False),  # don't deploy now
    )
    env = make_env(tmp_path, google, runner, prompter, interactive=True)
    assert install.main([], env) == 0
    assert prompter.answers == []
    assert runner.ran("gcloud auth login --update-adc")
    assert not runner.ran("tofu")
    assert google.sessions == [None, PROJECT]  # listing projects, then the project itself
    assert tfvars.parse_tfvars(env.tfvars.read_text()) == {
        "project_id": PROJECT,
        "monthly_budget": 20,
        "alert_emails": [ACCOUNT],
        "region": "europe-west9",
        "anti_burst_rolling_limit": 2,
        "anti_burst_rolling_hours": 6,
        "api_calls_limit": 100_000,
        "api_calls_window_hours": 1,
        "api_calls_action": "KILL",
        "notification_channels": {"all": [SLACK]},
    }
    budget_question = next(q for q in prompter.asked if q[1].startswith("Monthly budget"))
    assert budget_question[1] == "Monthly budget (EUR):"
    channel_question = next(q for q in prompter.asked if q[1].startswith("Where else"))
    assert channel_question[2] == "None (e-mail only)"  # nothing set yet
    advanced_question = next(q for q in prompter.asked if q[1].startswith("Adjust advanced"))
    assert advanced_question[2] is False  # Enter skips the advanced settings
    out = capsys.readouterr().out
    assert "asks 5 questions" in out
    assert f"monitoring/alerting/notifications?project={PROJECT}" in out
    assert "Notification channel  Defuse alerts (slack)" in out


def test_interactive_flags_skip_their_questions(tmp_path: Path) -> None:
    prompter = FakePrompter(
        ("text", PROJECT),  # SHUTDOWN still needs the typed project id without --yes
        ("autocomplete", None),  # region: us-central1
        ("confirm", True),  # deploy
    )
    runner = FakeRunner()
    env = make_env(tmp_path, FakeGoogle(), runner, prompter, interactive=True)
    argv = [
        "--project",
        PROJECT,
        "--budget",
        "5",
        "--action",
        "SHUTDOWN",
        "--emails",
        ACCOUNT,
        "--rolling-limit",
        "off",
        "--api-calls-limit",
        "off",
        "--unpriced-action",
        "kill",
        "--notification-channel",
        "off",
    ]
    prompter.answers.insert(0, ("confirm", True))  # enable APIs
    assert install.main(argv, env) == 0
    assert prompter.answers == []  # every advanced flag given: no "advanced" question
    assert runner.ran("tofu") == gcp.tofu_commands(yes=False)
    assert 'action = "SHUTDOWN"' in env.tfvars.read_text()
    assert 'unpriced_action = "KILL"' in env.tfvars.read_text()
    assert "notification_channels" not in env.tfvars.read_text()


ESSENTIAL_ANSWERS: tuple[tuple[str, Any], ...] = (
    ("autocomplete", None),  # project
    ("text", None),  # budget
    ("select", None),  # action
    ("text", None),  # e-mails
    ("autocomplete", None),  # region
)


def test_first_install_asks_5_questions_and_one_about_advanced_settings(tmp_path: Path) -> None:
    google = FakeGoogle(enabled=set(install.BOOTSTRAP_APIS))
    answers = list(ESSENTIAL_ANSWERS)
    answers[0], answers[1] = ("autocomplete", PROJECT), ("text", "20")
    prompter = FakePrompter(*answers, ("confirm", None))  # advanced settings: No by default
    env = make_env(tmp_path, google, prompter=prompter, interactive=True)
    assert install.main(["--no-apply"], env) == 0
    assert prompter.answers == []
    assert [kind for kind, _, _ in prompter.asked].count("confirm") == 1
    assert prompter.asked[-1][1].startswith("Adjust advanced settings?")
    assert tfvars.parse_tfvars(env.tfvars.read_text()) == {  # the rest: defaults
        "project_id": PROJECT,
        "monthly_budget": 20,
        "alert_emails": [ACCOUNT],
    }
    assert CHANNELS not in google.urls()  # no channel question, no listing


ADVANCED_TFVARS = (
    f'project_id = "{PROJECT}"\nmonthly_budget = 5\nalert_emails = ["{ACCOUNT}"]\n'
    "anti_burst_rolling_limit = 1.125\nanti_burst_rolling_hours = 12\n"
    'api_calls_limit = 100000.0\napi_calls_action = "KILL"\nunpriced_action = "KILL"\n'
    f'notification_channels = {{\n  all = ["{SLACK}"]\n}}\n'
    "anti_burst_monthly_percent = null\nupdate_check_enabled = false\ncustom = 1\n"
)
ADVANCED_VALUES = {
    "project_id": PROJECT,
    "monthly_budget": 5,
    "alert_emails": [ACCOUNT],
    "notification_channels": {"all": [SLACK]},
    "anti_burst_monthly_percent": None,
    "anti_burst_rolling_limit": 1.125,
    "anti_burst_rolling_hours": 12,
    "api_calls_limit": 100_000,
    "api_calls_window_hours": 1,
    "api_calls_action": "KILL",
    "unpriced_action": "KILL",
    "update_check_enabled": False,
    "custom": 1,
}


def test_rerun_without_the_advanced_questions_keeps_and_shows_them(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    google = FakeGoogle(enabled=set(install.BOOTSTRAP_APIS))
    prompter = FakePrompter(*ESSENTIAL_ANSWERS, ("confirm", False))
    env = make_env(tmp_path, google, prompter=prompter, interactive=True)
    env.tfvars.write_text(ADVANCED_TFVARS)
    assert install.main(["--no-apply"], env) == 0
    assert prompter.answers == []
    assert tfvars.parse_tfvars(env.tfvars.read_text()) == ADVANCED_VALUES
    text = env.tfvars.read_text()
    assert "# Kept from the previous file.\ncustom = 1\n" in text  # and nothing else there
    out = capsys.readouterr().out
    assert "Rolling window        1.125 EUR over 12 h" in out
    assert "API call guard        100,000 calls over 1 h: KILL" in out
    assert "Unpriced usage        KILL" in out
    assert "Notification channel  " + SLACK in out  # not listed: shown by name
    assert "Anti-burst            off (anti_burst_monthly_percent = null)" in out
    assert "update_check_enabled = false, custom = 1" in out


def test_rerun_with_yes_keeps_the_advanced_settings(tmp_path: Path) -> None:
    """Hand-edited `api_calls_limit = 100000.0`: the guard must survive a scripted re-run."""
    env = make_env(tmp_path, FakeGoogle(enabled=set(install.BOOTSTRAP_APIS)))
    env.tfvars.write_text(ADVANCED_TFVARS)
    assert install.main(["--yes", "--no-apply"], env) == 0
    assert tfvars.parse_tfvars(env.tfvars.read_text()) == ADVANCED_VALUES


def test_advanced_flag_needs_no_advanced_question(tmp_path: Path) -> None:
    google = FakeGoogle(enabled=set(install.BOOTSTRAP_APIS))
    prompter = FakePrompter(*ESSENTIAL_ANSWERS, ("confirm", False))
    env = make_env(tmp_path, google, prompter=prompter, interactive=True)
    env.tfvars.write_text(ADVANCED_TFVARS)
    assert (
        install.main(["--no-apply", "--api-calls-limit", "500", "--rolling-limit", "off"], env) == 0
    )
    assert prompter.answers == []
    expected = ADVANCED_VALUES | {"api_calls_limit": 500}
    del expected["anti_burst_rolling_limit"], expected["anti_burst_rolling_hours"]
    assert tfvars.parse_tfvars(env.tfvars.read_text()) == expected


def test_invalid_existing_setting_stops_a_scripted_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Dropped silently, the file would be written back without the guard, then applied."""
    google, runner = FakeGoogle(), FakeRunner()
    env = make_env(tmp_path, google, runner)
    previous = ADVANCED_TFVARS.replace("100000.0", "100000.5") + 'region = "nowhere"\n'
    env.tfvars.write_text(previous)
    assert install.main(["--yes"], env) == 1
    out = capsys.readouterr().out
    assert "api_calls_limit = 100000.5: Must be a whole number of calls" in out
    assert 'region = "nowhere": Not a region' in out
    assert env.tfvars.read_text() == previous
    assert not env.backup.exists()
    assert google.calls == []
    assert runner.commands == []


def test_invalid_existing_advanced_setting_is_asked_again(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    google = FakeGoogle(enabled=set(install.BOOTSTRAP_APIS))
    prompter = FakePrompter(
        *ESSENTIAL_ANSWERS,
        # No "Adjust advanced settings?": they are opened.
        ("confirm", None),  # rolling window: still on
        ("text", None),  # 1.125, a number from the file: Enter keeps it
        ("text", None),
        ("confirm", True),  # API call guard: its limit was lost, so off is suggested
        ("text", "2000"),
        ("text", None),
        ("select", None),  # KILL, as in the file
        ("select", None),  # unpriced
        ("select", None),  # channel
    )
    env = make_env(tmp_path, google, prompter=prompter, interactive=True)
    env.tfvars.write_text(ADVANCED_TFVARS.replace("100000.0", '"lots"'))
    assert install.main(["--no-apply"], env) == 0
    assert prompter.answers == []
    assert not any(q[1].startswith("Adjust advanced") for q in prompter.asked)
    out = capsys.readouterr().out
    assert "you will be asked again" in out
    assert 'api_calls_limit = "lots": Must be a whole number of calls' in out
    assert tfvars.parse_tfvars(env.tfvars.read_text()) == ADVANCED_VALUES | {
        "api_calls_limit": 2000
    }


def test_usage_lists_every_flag(capsys: pytest.CaptureFixture[str]) -> None:
    """The usage block of the module docstring: no flag left out, none that is gone."""
    with pytest.raises(SystemExit):
        install.parse_args(["--help"])
    flags = set(re.findall(r"--[a-z][a-z-]+", capsys.readouterr().out)) - {"--help"}
    usage = (install.__doc__ or "").split("Usage:")[1]
    assert "unpriced" in usage
    assert set(re.findall(r"--[a-z][a-z-]+", usage)) == flags


def test_switching_project_with_a_live_state_asks_first(tmp_path: Path) -> None:
    prompter = FakePrompter(("confirm", False))
    google = FakeGoogle()
    env = make_env(tmp_path, google, prompter=prompter, interactive=True)
    env.tfvars.write_text('project_id = "old-project-1"\nmonthly_budget = 5\n')
    env.state.write_text(live_state("old-project-1"))
    assert install.main(all_flags(), env) == 1  # --yes does not answer this one
    assert "Move Defuse from old-project-1" in prompter.asked[0][1]
    assert google.calls == []


def test_switching_project_reads_the_state_not_the_tfvars(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A missing tfvars must not hide that deploy/ protects another project."""
    google, runner = FakeGoogle(), FakeRunner()
    env = make_env(tmp_path, google, runner)
    env.state.write_text(live_state("old-project-1"))
    assert install.main(all_flags(), env) == 1
    assert "must be confirmed in a terminal" in capsys.readouterr().out
    assert google.calls == []
    assert not runner.ran("tofu")


def test_unreadable_tfvars_stops_instead_of_dropping_settings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    google = FakeGoogle()
    env = make_env(tmp_path, google)
    env.tfvars.write_text("api_calls_limit = var.limit * 2\n")
    assert install.main(all_flags(), env) == 1
    assert "Cannot read deploy/terraform.tfvars" in capsys.readouterr().out
    assert google.calls == []


def test_shutdown_picked_in_the_menu_is_typed_even_with_yes(tmp_path: Path) -> None:
    prompter = FakePrompter(
        ("select", "SHUTDOWN"),
        ("text", "nope"),  # wrong id: back to the menu
        ("select", "NONE"),
    )
    env = make_env(tmp_path, prompter=prompter, interactive=True)
    installer = install.Installer(install.parse_args(["--yes"]), env)
    assert installer.ask_action(PROJECT, "DISABLE_BILLING") == "NONE"
    assert prompter.answers == []


def test_shutdown_given_by_flag_is_confirmed_by_yes(tmp_path: Path) -> None:
    env = make_env(tmp_path, prompter=FakePrompter(), interactive=True)
    installer = install.Installer(install.parse_args(["--yes", "--action", "SHUTDOWN"]), env)
    assert installer.ask_action(PROJECT, "DISABLE_BILLING") == "SHUTDOWN"


# --- Notification channel ----------------------------------------------------------------

OTHER = f"projects/{PROJECT}/notificationChannels/333"


def channel_installer(
    tmp_path: Path, *answers: tuple[str, Any], argv: list[str] | None = None
) -> tuple[install.Installer, FakePrompter]:
    prompter = FakePrompter(*answers)
    env = make_env(tmp_path, prompter=prompter, interactive=True)
    return install.Installer(install.parse_args(argv or []), env), prompter


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (None, {"all": [SLACK, CHAT], "kill_switch": [OTHER]}),  # default: keep both
        ("Ops room (google_chat)", {"all": [CHAT], "kill_switch": [OTHER]}),
        ("None (e-mail only)", {"kill_switch": [OTHER]}),
    ],
)
def test_channel_question_keeps_the_other_kinds(
    tmp_path: Path, answer: str | None, expected: dict[str, list[str]]
) -> None:
    installer, prompter = channel_installer(tmp_path, ("select", answer))
    prefill = {"notification_channels": {"kill_switch": [OTHER], "all": [SLACK, CHAT]}}
    assert installer.ask_channels(prefill, FakeGoogle(), PROJECT) == expected
    assert prompter.asked[0][2] == "Keep the current 2 channels"
    assert installer.channel_labels[CHAT] == "Ops room (google_chat)"


def test_channel_question_preselects_the_current_channel(tmp_path: Path) -> None:
    installer, prompter = channel_installer(tmp_path, ("select", None))
    # The file names the project by number, the API by id: same channel id, same channel.
    current = "projects/123456789/notificationChannels/222"
    prefill = {"notification_channels": {"all": [current]}}
    assert installer.ask_channels(prefill, FakeGoogle(), PROJECT) == {"all": [current]}
    assert prompter.asked[0][2] == "Ops room (google_chat)"


@pytest.mark.parametrize(
    "failure",
    [
        FakeResponse(
            403,
            {
                "error": {
                    "message": "Cloud Monitoring API has not been used in project 1 before",
                    "status": "PERMISSION_DENIED",
                    "details": [{"reason": "SERVICE_DISABLED"}],
                }
            },
        ),
        FakeResponse(403, {"error": {"message": "denied [monitoring]"}}),
    ],
)
def test_channel_listing_failure_falls_back_to_typing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], failure: FakeResponse
) -> None:
    prompter = FakePrompter(
        ("confirm", True),  # adjust advanced settings: only the channel has no flag
        ("select", "Enter a channel name"),
        ("text", OTHER),
    )
    google = FakeGoogle(channels=failure)
    env = make_env(tmp_path, google, prompter=prompter, interactive=True)
    argv = ["--action", "NONE", "--region", "us-central1", "--rolling-limit", "off"]
    assert install.main(all_flags("--no-apply", "--api-calls-limit", "off", *argv), env) == 0
    assert prompter.answers == []
    assert CHANNELS in google.urls("GET")
    assert not any("monitoring" in url for url in google.urls("POST"))  # nothing enabled for it
    assert tfvars.parse_tfvars(env.tfvars.read_text())["notification_channels"] == {"all": [OTHER]}
    out = capsys.readouterr().out
    assert "Could not list the notification channels" in out
    assert "Notification channel  " + OTHER in out
    channel_question = next(q for q in prompter.asked if q[1].startswith("Where else"))
    assert channel_question[2] == "None (e-mail only)"


def test_channel_listing_error_of_any_kind_is_only_a_note(tmp_path: Path) -> None:
    class Offline(FakeGoogle):
        def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
            raise ConnectionError("network is down")

    # The current channel cannot be listed: it is offered as it is, and pre-selected.
    installer, prompter = channel_installer(tmp_path, ("select", None))
    prefill = {"notification_channels": {"all": [OTHER]}}
    assert installer.ask_channels(prefill, Offline(), PROJECT) == {"all": [OTHER]}
    assert prompter.asked[0][2] == f"{OTHER} (current)"


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        (["--notification-channel", CHAT], {"all": [CHAT], "kill_switch": [OTHER]}),
        (["--notification-channel", "off"], {"kill_switch": [OTHER]}),
        ([], {"all": [SLACK, OTHER], "kill_switch": [OTHER]}),  # no flag: as it was
    ],
)
def test_channel_flag_without_a_terminal(
    tmp_path: Path, flags: list[str], expected: dict[str, list[str]]
) -> None:
    google = FakeGoogle(enabled=set(install.BOOTSTRAP_APIS))
    env = make_env(tmp_path, google)
    env.tfvars.write_text(
        f'project_id = "{PROJECT}"\nmonthly_budget = 5\nalert_emails = ["{ACCOUNT}"]\n'
        f'notification_channels = {{\n  all = ["{SLACK}", "{OTHER}"]\n'
        f'  kill_switch = ["{OTHER}"]\n}}\n'
    )
    assert install.main(["--yes", "--no-apply", *flags], env) == 0
    assert tfvars.parse_tfvars(env.tfvars.read_text())["notification_channels"] == expected
    assert CHANNELS not in google.urls()  # no question, no listing


def test_channels_row() -> None:
    settings = install.Settings(PROJECT, 5, [ACCOUNT])
    assert install.channels_row(settings, {}) == "[dim]e-mail only[/]"
    settings.notification_channels = {"all": [SLACK, OTHER], "silence": [CHAT]}
    assert install.channels_row(settings, {SLACK: "Defuse [x] (slack)"}) == (
        f"Defuse \\[x] (slack), {OTHER} (+ channels for silence)"
    )
    settings.notification_channels = {"silence": [CHAT]}
    assert install.channels_row(settings, {}) == "[dim]e-mail only[/] (+ channels for silence)"


# --- Firestore free quota -----------------------------------------------------------------

DATABASES = f"https://firestore.googleapis.com/v1/projects/{PROJECT}/databases"


class GoogleWithFirestore(FakeGoogle):
    def __init__(self, databases: FakeResponse) -> None:
        super().__init__(enabled=set(install.BOOTSTRAP_APIS))
        self.databases = databases

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        if url == DATABASES:
            return self.databases
        return super().request(method, url, **kwargs)


SERVICE_DISABLED = FakeResponse(
    403, {"error": {"message": "disabled", "details": [{"reason": "SERVICE_DISABLED"}]}}
)


@pytest.mark.parametrize(
    ("databases", "warned"),
    [
        (FakeResponse(200, {}), True),  # API enabled, no database
        (SERVICE_DISABLED, True),  # API never enabled: no database either
        (
            FakeResponse(200, {"databases": [{"name": f"projects/{PROJECT}/databases/(default)"}]}),
            False,
        ),
        (
            FakeResponse(200, {"databases": [{"name": f"projects/{PROJECT}/databases/defuse"}]}),
            False,
        ),
        (FakeResponse(500, {"error": {"message": "oops"}}), False),  # cannot tell: say nothing
    ],
)
def test_install_warns_that_defuse_takes_the_free_firestore_quota(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], databases: FakeResponse, warned: bool
) -> None:
    """Google gives the free quota to the first database created in a project."""
    env = make_env(tmp_path, GoogleWithFirestore(databases))
    assert install.main(all_flags("--no-apply"), env) == 0
    assert ("has no Firestore database yet" in capsys.readouterr().out) is warned


def test_summary_shows_the_early_cut() -> None:
    """The anti-burst's month window is the main protection: always on the summary."""
    s = install.Settings(project_id="p", monthly_budget=0.2, alert_emails=[ACCOUNT])
    eur = "{} EUR".format
    assert install.early_cut_row(s, eur) == (
        "acts when the month's estimate reaches 100% of the budget (0.2 EUR), checked every 5 minutes"
    )
    s.action = "NONE"
    assert install.early_cut_row(s, eur).startswith("alerts when")
    s.kept = {"anti_burst_monthly_percent": 50}
    assert "50% of the budget (0.1 EUR)" in install.early_cut_row(s, eur)
    s.kept = {"anti_burst_enabled": False}
    assert "only the budget notification acts" in install.early_cut_row(s, eur)
