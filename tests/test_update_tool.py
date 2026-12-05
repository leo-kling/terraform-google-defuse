import argparse
from typing import Any

import pytest

import update
from update import UpdateError, latest_tag


class FakeGit:
    """git and tofu, in memory: `results` maps a command prefix to (code, output)."""

    def __init__(self, tags: str = "v0.1 v1.0.0 v1.1.0 v1.10.0", head: str = "v1.0.0") -> None:
        self.results: dict[str, tuple[int, str]] = {
            "git status": (0, ""),
            "git fetch": (0, ""),
            "git tag": (0, tags),
            "git merge-base": (1, ""),
            "git describe": (0, head),
            "git checkout": (0, ""),
            "tofu": (0, ""),
        }
        self.ran: list[str] = []

    def __call__(self, command: list[str], *, capture: bool = False) -> tuple[int, str]:
        line = " ".join(command)
        self.ran.append(line)
        return next(r for prefix, r in self.results.items() if line.startswith(prefix))


def args(**kwargs: Any) -> argparse.Namespace:
    return argparse.Namespace(**{"yes": False, "no_deploy": False, **kwargs})


def test_latest_tag_compares_numbers_not_text() -> None:
    assert latest_tag("v1.9.0 v1.10.0 v0.1 junk") == ("v1.10.0", (1, 10, 0))
    assert latest_tag("v0.1") is None


def test_update_checks_out_the_latest_release_and_deploys() -> None:
    git = FakeGit()
    assert update.update(args(), git, ask=lambda _q: True) == 0
    assert "git checkout --quiet v1.10.0" in git.ran
    assert [line for line in git.ran if line.startswith("tofu")] == [
        "tofu -chdir=deploy init -input=false",
        "tofu -chdir=deploy apply",
    ]


def test_already_up_to_date_changes_nothing() -> None:
    git = FakeGit()
    git.results["git merge-base"] = (0, "")
    assert update.update(args(), git, ask=lambda _q: True) == 0
    assert not any(line.startswith(("git checkout", "tofu")) for line in git.ran)


def test_saying_no_changes_nothing() -> None:
    git = FakeGit()
    assert update.update(args(), git, ask=lambda _q: False) == 1
    assert not any(line.startswith(("git checkout", "tofu")) for line in git.ran)


def test_local_changes_stop_before_fetching() -> None:
    git = FakeGit()
    git.results["git status"] = (0, " M variables.tf")
    with pytest.raises(UpdateError, match="local changes"):
        update.update(args(), git)
    assert git.ran == ["git status --porcelain --untracked-files=no"]


def test_major_version_is_never_installed_with_yes() -> None:
    git = FakeGit(tags="v1.0.0 v2.0.0")
    with pytest.raises(UpdateError, match="major version"):
        update.update(args(yes=True), git)
    assert not any(line.startswith("git checkout") for line in git.ran)


def test_no_deploy_only_checks_out() -> None:
    git = FakeGit()
    assert update.update(args(yes=True, no_deploy=True), git) == 0
    assert "git checkout --quiet v1.10.0" in git.ran
    assert not any(line.startswith("tofu") for line in git.ran)
