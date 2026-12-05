"""Update a Defuse checkout to the latest release, then deploy it.

1. checks that the checkout has no local change to tracked files (terraform.tfvars
   is not tracked: it is kept)
2. fetches the release tags and picks the latest vX.Y.Z
3. shows what changes, asks, and checks the release out
4. deploys it like `mise run deploy` (OpenTofu shows the plan and asks again)

Usage: mise run update [--yes] [--no-deploy]
A new major version (2.0 after 1.x) may need changes to terraform.tfvars: it is
never installed with --yes, read its release notes first.
"""

import argparse
import re
import sys
from collections.abc import Callable

from gcp import console
from install import Runner, run_command, tofu_commands

REPOSITORY = "https://github.com/leo-kling/terraform-google-defuse"

TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
Version = tuple[int, int, int]


class UpdateError(Exception):
    pass


def latest_tag(tags: str) -> tuple[str, Version] | None:
    found = [(t, m) for t in tags.split() if (m := TAG.match(t))]
    if not found:
        return None
    tag, match = max(found, key=lambda tm: tuple(map(int, tm[1].groups())))
    return tag, (int(match[1]), int(match[2]), int(match[3]))


def git(runner: Runner, *args: str) -> str:
    code, out = runner(["git", *args], capture=True)
    if code != 0:
        raise UpdateError(f"`git {' '.join(args)}` failed (exit {code}).")
    return out.strip()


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
    git(runner, "fetch", "--tags", "--quiet", "origin")
    latest = latest_tag(git(runner, "tag", "--list", "v*"))
    if latest is None:
        raise UpdateError("No release tag found (vX.Y.Z).")
    tag, version = latest
    code, _ = runner(["git", "merge-base", "--is-ancestor", tag, "HEAD"], capture=True)
    if code == 0:
        console.print(f"✔ Already up to date ({tag} or later).")
        return 0
    current = git(runner, "describe", "--tags", "--always")
    current_tag = latest_tag(current)
    major = current_tag is not None and version[0] > current_tag[1][0]
    console.print(
        f"Defuse [bold]{current}[/] → [bold]{tag}[/]. What changed: {REPOSITORY}/releases"
    )
    if major:
        console.print(
            "[bold yellow]New major version:[/] it may need changes to terraform.tfvars."
            " Read the release notes before going on."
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
