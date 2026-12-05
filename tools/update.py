"""Update a Defuse checkout to the latest release, then deploy it.

1. checks that the checkout has no local change to tracked files (terraform.tfvars
   is not tracked: it is kept)
2. fetches the release tags and picks the latest vX.Y.Z
3. shows what changes, asks, and checks the release out
4. deploys it like `mise run deploy` (OpenTofu shows the plan and asks again)

Usage: mise run update [--yes] [--no-deploy]
A new major version (2.0 after 1.x) may need changes to terraform.tfvars: it is
never installed with --yes, read its release notes first. The same goes when the
version of the checkout cannot be told (no release tag behind it).
"""

import argparse
import re
import sys
from collections.abc import Callable

from gcp import REPOSITORY, Runner, console, run_command, tofu_commands

TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
Version = tuple[int, int, int]


class UpdateError(Exception):
    pass


def latest_tag(tags: str) -> tuple[str, Version] | None:
    found = [(t, (int(m[1]), int(m[2]), int(m[3]))) for t in tags.split() if (m := TAG.match(t))]
    return max(found, key=lambda found_tag: found_tag[1], default=None)


def git(runner: Runner, *args: str) -> str:
    code, out = runner(["git", *args], capture=True)
    if code != 0:
        raise UpdateError(f"`git {' '.join(args)}` failed (exit {code}).")
    return out.strip()


def current_version(runner: Runner) -> Version | None:
    """The release the checkout is on or ahead of: the nearest vX.Y.Z tag behind HEAD.

    None when there is none (no tag, shallow clone, or a tag that is not a release).
    """
    command = ["git", "describe", "--tags", "--abbrev=0", "--match", "v[0-9]*"]
    code, out = runner(command, capture=True)
    found = latest_tag(out) if code == 0 else None
    return found[1] if found else None


def update(
    args: argparse.Namespace,
    runner: Runner = run_command,
    ask: Callable[[str], bool] | None = None,
) -> int:
    ask = ask or (lambda question: input(f"{question} [y/N] ").strip().lower() in {"y", "yes"})
    if git(runner, "status", "--porcelain", "--untracked-files=no"):
        raise UpdateError(
            "This checkout has local changes: commit or stash them first"
            " (deploy/terraform.tfvars is not tracked, it is never touched)."
        )
    code, _ = runner(["git", "fetch", "--tags", "--quiet", "origin"], capture=True)
    if code != 0:
        raise UpdateError(
            "Cannot fetch the releases from `origin`: this folder must be a git clone of"
            f" Defuse, online. Otherwise, download the latest release: {REPOSITORY}/releases"
        )
    latest = latest_tag(git(runner, "tag", "--list", "v*"))
    if latest is None:
        raise UpdateError(f"No Defuse release published yet: {REPOSITORY}/releases")
    tag, version = latest
    code, _ = runner(["git", "merge-base", "--is-ancestor", tag, "HEAD"], capture=True)
    if code == 0:
        console.print(f"✔ Already up to date ({tag} or later).")
        return 0
    shown = git(runner, "describe", "--tags", "--always")  # v1.2.0-3-g1a2b3c4, or a sha
    current = current_version(runner)
    console.print(f"Defuse [bold]{shown}[/] → [bold]{tag}[/]. What changed: {REPOSITORY}/releases")
    # Unknown current version: it may be a major update, so it is treated as one.
    if current is None or version[0] > current[0]:
        if current is None:
            console.print(
                "[bold yellow]Cannot tell which version this checkout is on[/] (no release"
                " tag behind it): this may be a new major version."
            )
        else:
            console.print("[bold yellow]New major version.[/]")
        console.print(
            "A major version may need changes to terraform.tfvars. Read the release notes"
            " before going on."
        )
        if args.yes:
            raise UpdateError(
                "A major version is never installed with --yes: run it in a terminal."
            )
    if not args.yes and not ask(f"Check out {tag}{'' if args.no_deploy else ' and deploy it'}?"):
        console.print("Nothing changed.")
        return 1
    git(runner, "checkout", "--quiet", tag)
    console.print(f"✔ Checked out {tag}")
    if args.no_deploy:
        console.print("Deploy it with `mise run deploy`.")
        return 0
    for command in tofu_commands(args.yes):
        code, _ = runner(command)
        if code != 0:
            console.print(
                f"[red]OpenTofu stopped (exit {code}).[/] Fix it, then `mise run deploy`."
            )
            return code
    console.print(f"✔ Defuse {tag} is deployed.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Update Defuse to the latest release and deploy it."
    )
    parser.add_argument("--yes", "-y", action="store_true", help="no questions (not for majors)")
    parser.add_argument("--no-deploy", action="store_true", help="only check the release out")
    args = parser.parse_args(argv)
    try:
        return update(args)
    except UpdateError as err:
        console.print(f"[red]{err}[/]")
        return 1


if __name__ == "__main__":
    sys.exit(main())
