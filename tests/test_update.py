import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from defuse import __version__
from defuse.state import State
from defuse.update import LATEST, check_for_update, parse_version
from tests.conftest import Logs, MemoryStore

NOW = datetime(2026, 12, 15, 12, tzinfo=UTC)
TAG = "https://github.com/leo-kling/terraform-google-defuse/releases/tag/v"


class FakeGitHub:
    def __init__(self, version: str | None = "1.2.0") -> None:
        self.version = version
        self.urls: list[str] = []
        self.down = False

    def __call__(self, url: str) -> str | None:
        self.urls.append(url)
        if self.down:
            raise OSError("network unreachable")
        return f"{TAG}{self.version}" if self.version else None


def updates(logs: Logs) -> list[str]:
    return [a["message"] for a in logs.alerts if "is out" in a["message"]]


def test_version_matches_pyproject() -> None:
    pyproject = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    assert __version__ == pyproject["project"]["version"]


def test_parse_version() -> None:
    assert parse_version(f"{TAG}1.10.2") == (1, 10, 2)
    assert parse_version(f"{TAG}2.0.0-rc1") is None
    assert parse_version("https://github.com/x/releases") is None


def test_newer_release_alerts_once_then_every_30_days(store: MemoryStore, logs: Logs) -> None:
    github, state = FakeGitHub(), State(store)
    assert check_for_update("p", state, NOW, current="1.0.0", fetch=github) == "1.2.0"
    assert github.urls == [LATEST]
    [message] = updates(logs)
    assert "Defuse 1.2.0 is out; p runs 1.0.0" in message
    assert "mise run update" in message
    # Same day: GitHub is not asked again.
    check_for_update("p", state, NOW + timedelta(hours=3), current="1.0.0", fetch=github)
    assert len(github.urls) == 1
    # Next days: asked again, but no new e-mail until the reminder.
    for day in range(1, 10):
        check_for_update("p", state, NOW + timedelta(days=day), current="1.0.0", fetch=github)
    assert len(updates(logs)) == 1
    check_for_update("p", state, NOW + timedelta(days=31), current="1.0.0", fetch=github)
    assert len(updates(logs)) == 2
    # A newer release is e-mailed right away.
    github.version = "1.3.0"
    check_for_update("p", state, NOW + timedelta(days=32), current="1.0.0", fetch=github)
    assert len(updates(logs)) == 3


@pytest.mark.parametrize("latest", ["1.0.0", "0.9.9", None])
def test_up_to_date_says_nothing(store: MemoryStore, logs: Logs, latest: str | None) -> None:
    result = check_for_update("p", State(store), NOW, current="1.0.0", fetch=FakeGitHub(latest))
    assert result is None
    assert logs.alerts == []


def test_github_down_is_never_an_alert(store: MemoryStore, logs: Logs) -> None:
    github = FakeGitHub()
    github.down = True
    assert check_for_update("p", State(store), NOW, current="1.0.0", fetch=github) is None
    assert logs.alerts == []
    assert logs.errors == []
