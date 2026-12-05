import argparse
from typing import Any

import pytest

import update
from update import UpdateError, latest_tag


class FakeGit:
    """git and tofu, in memory: `results` maps a command prefix to (code, output)."""

    def __init__(
        self,
        tags: str = "v0.1 v1.0.0 v1.1.0 v1.10.0",
        head: str = "v1.0.0",
        nearest: str = "v1.0.0",
    ) -> None:
        self.results: dict[str, tuple[int, str]] = {
            "git status": (0, ""),
            "git fetch": (0, ""),
            "git tag": (0, tags),
            "git merge-base": (1, ""),
            # The nearest release tag behind HEAD (exit 128: none), then what is shown.
            "git describe --tags --abbrev=0": (0, nearest) if nearest else (128, ""),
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


def test_no_clone_or_no_release_says_where_to_get_one() -> None:
    """Found on a real run: a downloaded copy has no origin, and before 1.0 nothing is out."""
    git = FakeGit()
    git.results["git fetch"] = (128, "")
    with pytest.raises(UpdateError, match="must be a git clone of Defuse"):
        update.update(args(), git, ask=lambda _q: True)
    git = FakeGit(tags="v0.1")
    with pytest.raises(UpdateError, match="No Defuse release published yet: https://"):
        update.update(args(), git, ask=lambda _q: True)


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


def test_major_version_is_seen_when_ahead_of_a_tag() -> None:
    """`git describe` says v1.2.0-3-g1a2b3c4 there: the nearest tag gives the version."""
    git = FakeGit(tags="v1.2.0 v2.0.0", head="v1.2.0-3-g1a2b3c4", nearest="v1.2.0")
    with pytest.raises(UpdateError, match="major version"):
        update.update(args(yes=True), git)
    assert not any(line.startswith("git checkout") for line in git.ran)
    assert "git describe --tags --abbrev=0 --match v[0-9]*" in git.ran


def test_minor_update_ahead_of_a_tag_is_installed_with_yes() -> None:
    git = FakeGit(tags="v1.2.0 v1.3.0", head="v1.2.0-3-g1a2b3c4", nearest="v1.2.0")
    assert update.update(args(yes=True, no_deploy=True), git) == 0
    assert "git checkout --quiet v1.3.0" in git.ran


@pytest.mark.parametrize("nearest", ["", "v0.1", "v1.0.0-rc1"])
def test_unknown_current_version_is_treated_as_major(
    nearest: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """No release tag behind HEAD (a bare sha): never installed with --yes, asked otherwise."""
    git = FakeGit(tags="v1.0.0 v1.1.0", head="1a2b3c4", nearest=nearest)
    with pytest.raises(UpdateError, match="major version"):
        update.update(args(yes=True), git)
    assert not any(line.startswith(("git checkout", "tofu")) for line in git.ran)
    assert "Cannot tell which version" in capsys.readouterr().out

    git = FakeGit(tags="v1.0.0 v1.1.0", head="1a2b3c4", nearest=nearest)
    assert update.update(args(no_deploy=True), git, ask=lambda _q: True) == 0
    assert "git checkout --quiet v1.1.0" in git.ran


def test_no_deploy_only_checks_out() -> None:
    git = FakeGit()
    assert update.update(args(yes=True, no_deploy=True), git) == 0
    assert "git checkout --quiet v1.10.0" in git.ran
    assert not any(line.startswith("tofu") for line in git.ran)
