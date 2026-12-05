"""Run every check in parallel, with a live board: what CI runs, in a few seconds.

Rows (all independent, so all run at once):
  format        ruff format --check            (--fix: ruff format)
  lint          ruff check                     (--fix: ruff check --fix)
  types         mypy (strict)
  tests         pytest
  requirements  src/requirements.txt matches uv.lock
  tofu fmt      tofu fmt -check                (--fix: tofu fmt)
  tofu module   tofu init + validate of the module (repository root)
  tofu test     tofu test of the module (tests/tofu, mocked providers)
  tofu deploy   tofu init + validate in deploy/

Logs of the last run (gitignored): .logs/check/<row>.log. Without a terminal
(CI, pipe), the board is replaced by one line per row.

Usage: mise run check [--fix]
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rich.console import RenderableType

ROOT = Path(__file__).resolve().parents[1]
LOGS = ROOT / ".logs" / "check"
PY = ["src", "tests", "tools"]
EXPORT = "uv export --frozen --no-dev --no-emit-project --no-header -q"
# "===== 2 failed, 88 passed in 0.31s =====" (or "90 passed in 0.25s" with -q).
PYTEST_SUMMARY = re.compile(r"(?:(\d+) failed, )?(\d+) passed")
# "Success! 37 passed, 0 failed." / "Failure! 36 passed, 1 failed."
TOFU_TEST_SUMMARY = re.compile(r"(\d+) passed, (\d+) failed")
# "tofu test" runs at the root alongside "tofu module": its own data dir
# (providers) and a read-only lock file, so the two inits never write the same
# files. Under .logs/, which is gitignored.
TOFU_TEST_DATA = ".logs/check/tofu-test-data"


@dataclass
class Row:
    name: str
    commands: list[list[str]]  # run in order, the first failure stops the row
    env: dict[str, str] = field(default_factory=dict)  # added to the environment
    state: str = "pending"  # pending | running | passed | failed
    detail: str = ""
    started: float | None = None
    ended: float | None = None
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def log(self) -> Path:
        return LOGS / f"{self.name.replace(' ', '-')}.log"

    def elapsed(self) -> str:
        if self.started is None:
            return ""
        return f"{(self.ended or time.monotonic()) - self.started:.1f}s"


def rows(fix: bool) -> list[Row]:
    def tofu(folder: str) -> list[list[str]]:
        return [
            ["tofu", f"-chdir={folder}", "init", "-backend=false", "-input=false", "-no-color"],
            ["tofu", f"-chdir={folder}", "validate", "-no-color"],
        ]

    return [
        Row("format", [["ruff", "format", *([] if fix else ["--check"]), *PY]]),
        Row("lint", [["ruff", "check", *(["--fix"] if fix else []), *PY]]),
        Row("types", [["mypy"]]),
        Row("tests", [["pytest", "-p", "no:cacheprovider"]]),
        Row("requirements", [["bash", "-c", f"{EXPORT} | diff - src/requirements.txt"]]),
        Row(
            "tofu fmt",
            # The module's own files, then deploy/ (not -recursive at the root: .venv...).
            [
                ["tofu", "fmt", *([] if fix else ["-check"]), "."],
                ["tofu", "fmt", *([] if fix else ["-check"]), "-recursive", "deploy"],
                ["tofu", "fmt", *([] if fix else ["-check"]), "-recursive", "tests/tofu"],
            ],
        ),
        Row("tofu module", tofu(".")),
        Row(
            "tofu test",
            [
                [
                    "tofu",
                    "init",
                    "-backend=false",
                    "-input=false",
                    "-lockfile=readonly",
                    "-no-color",
                ],
                ["tofu", "test", "-test-directory=tests/tofu", "-no-color"],
            ],
            env={"TF_DATA_DIR": TOFU_TEST_DATA},
        ),
        Row("tofu deploy", tofu("deploy")),
    ]


def run(row: Row) -> None:
    row.started, row.state = time.monotonic(), "running"
    with row.log.open("w") as log:
        for command in row.commands:
            env = "".join(f"{k}={v} " for k, v in row.env.items())
            log.write(f"$ {env}{' '.join(command)}\n")
            log.flush()
            try:
                result = subprocess.run(
                    command,
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    check=False,
                    env={**os.environ, **row.env},
                )
            except FileNotFoundError:
                result = subprocess.CompletedProcess(command, 127, "", f"{command[0]}: not found\n")
            log.write(result.stdout + result.stderr)
            log.flush()
            if row.name == "tests" and (match := PYTEST_SUMMARY.search(result.stdout)):
                failed, passed = match.groups()
                row.detail = (
                    f"{failed} failed / {int(failed) + int(passed)}"
                    if failed
                    else f"{passed} tests"
                )
            if row.name == "tofu test" and (match := TOFU_TEST_SUMMARY.search(result.stdout)):
                passed, failed = match.groups()
                row.detail = (
                    f"{failed} failed / {int(failed) + int(passed)}"
                    if int(failed)
                    else f"{passed} tests"
                )
            if result.returncode != 0:
                row.ended, row.state = time.monotonic(), "failed"
                row.detail = row.detail or _last_line(result.stdout + result.stderr)
                return
    row.ended, row.state = time.monotonic(), "passed"


def _last_line(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[-1][:70] if lines else ""


def board(all_rows: list[Row]) -> RenderableType:
    from rich.console import Group  # noqa: PLC0415 - optional without a terminal
    from rich.spinner import Spinner  # noqa: PLC0415
    from rich.table import Table  # noqa: PLC0415
    from rich.text import Text  # noqa: PLC0415

    icons = {"pending": "·", "passed": "✅", "failed": "❌"}
    styles = {"pending": "dim", "running": "cyan", "passed": "green", "failed": "bold red"}
    table = Table.grid(padding=(0, 2))
    for row in all_rows:
        icon = Spinner("dots", style="cyan") if row.state == "running" else Text(icons[row.state])
        table.add_row(
            icon,
            Text(row.name, style=styles[row.state]),
            Text(row.detail, style="dim" if row.state != "failed" else "red"),
            Text(row.elapsed(), style="dim"),
        )
    done = sum(r.state in {"passed", "failed"} for r in all_rows)
    failed = sum(r.state == "failed" for r in all_rows)
    summary = Text(
        f"\n🧪 {done}/{len(all_rows)} done · {failed} failed",
        style="bold red" if failed else "bold",
    )
    return Group(table, summary)


def run_all(all_rows: list[Row]) -> None:
    interactive = sys.stdout.isatty()
    with ThreadPoolExecutor(max_workers=len(all_rows)) as pool:
        futures = [pool.submit(run, row) for row in all_rows]
        if interactive:
            from rich.live import Live  # noqa: PLC0415

            with Live(board(all_rows), refresh_per_second=10) as live:
                while not all(f.done() for f in futures):
                    live.update(board(all_rows))
                    time.sleep(0.1)
                live.update(board(all_rows))
        else:
            for row, future in zip(all_rows, futures, strict=True):
                future.result()
                print(f"{'ok  ' if row.state == 'passed' else 'FAIL'} {row.name} {row.detail}")
        for future in futures:
            future.result()


def main() -> int:
    parser = argparse.ArgumentParser(description="Run every check in parallel.")
    parser.add_argument(
        "--fix", action="store_true", help="format and auto-fix instead of only checking"
    )
    args = parser.parse_args()

    LOGS.mkdir(parents=True, exist_ok=True)
    all_rows = rows(args.fix)
    run_all(all_rows)

    failed = [r for r in all_rows if r.state == "failed"]
    for row in failed:
        tail = "\n".join(row.log.read_text(errors="replace").splitlines()[-25:])
        print(f"\n❌ {row.name} ({row.log.relative_to(ROOT)}):\n{tail}")
    if failed and not args.fix and any(r.name in {"format", "tofu fmt"} for r in failed):
        print("\nTip: `mise run check --fix` formats the code.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
