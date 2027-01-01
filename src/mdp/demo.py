"""Offline demo. It runs the same commands a user would type and prints each of them."""

from __future__ import annotations

import shlex
import shutil
from pathlib import Path

import typer

from mdp import examples
from mdp.errors import MdpError

MARKER = ".mdp-demo"


def run_demo(out: Path) -> None:
    """Recreate `out` and run update (three times), check, CSV import, rolls and queries."""
    if out.exists():
        if not (out / MARKER).is_file():
            raise MdpError(f"{out} exists and was not created by the demo; choose another --out")
        shutil.rmtree(out)
    out.mkdir(parents=True)
    (out / MARKER).touch()
    examples.write_all(out / "input")

    data = f"--data {shlex.quote((out / 'data').as_posix())}"
    inputs = shlex.quote((out / "input").as_posix())
    reports = shlex.quote((out / "reports").as_posix())
    exported = shlex.quote((out / "bars.parquet").as_posix())
    daily = "--symbols SYNA,SYNB --start 2024-01-01 --end 2024-07-01"

    _say("All prices below are invented. Nothing is downloaded from the internet.")
    _say("1. First update, then the same update again: no request, no new row.")
    _run(f"update --provider synthetic {daily} {data}")
    _run(f"update --provider synthetic {daily} {data}")
    _say("2. Forced re-download of the same range: every row arrives again, none is added.")
    _run(f"update --provider synthetic {daily} --refresh {data}")
    _run(
        "update --provider synthetic --symbols SYNA --timeframe 1Min "
        f"--start 2024-06-24 --end 2024-06-29 {data}"
    )
    _say("3. Quality check of the store, then of an export with planted defects (exit code 1).")
    _run(f"check {data} --report-dir {reports}/store")
    _run(
        f"check --csv {inputs}/defects/SYNX.csv --tz America/New_York "
        f"--report-dir {reports}/defects",
        expected=1,
    )
    _say("4. Futures contracts from CSV, joined into a back-adjusted continuous series.")
    _run(
        f"update --provider csv --path {inputs}/futures/bars --dataset futures "
        f"--tz America/Chicago {data}"
    )
    _run(
        f"continuous --dataset futures --contracts {inputs}/futures/contracts.csv --root ZZ {data}"
    )
    _say("5. SQL over the Parquet files, and an export in the Bars contract format.")
    _run(
        "query --sql 'SELECT dataset, timeframe, symbol, count(*) AS bars, "  # noqa: S608
        "count(DISTINCT ts) AS distinct_ts, min(ts) AS first_ts, max(ts) AS last_ts "
        f"FROM bars GROUP BY ALL ORDER BY ALL' {data}"
    )
    _run(f"query --dataset synthetic --symbols SYNA --out {exported} {data}")
    _say(f"Open {(out / 'reports/defects/quality.html').as_posix()} to see the report.")


def _say(text: str) -> None:
    typer.echo(f"\n# {text}")


def _run(command: str, expected: int = 0) -> None:
    from mdp.cli import app

    typer.echo(f"\n$ mdp {command}")
    code = app(shlex.split(command), standalone_mode=False) or 0
    if code != expected:
        raise MdpError(f"the demo expected exit code {expected}, got {code}")
