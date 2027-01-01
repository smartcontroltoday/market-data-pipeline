"""Opt-in live check against Alpaca market data. Not part of the test suite or CI.

Usage: uv run python scripts/live_check.py [--feed iex]

Needs APCA_API_KEY_ID and APCA_API_SECRET_KEY in the environment or in .env; without them it
prints SKIPPED and exits 0. It sends a few GET requests to the historical bars endpoint and
nothing else. Downloaded bars go to a temporary directory that is deleted at the end, and only
row counts are printed, because Alpaca data must not be redistributed.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import pandas as pd

from mdp.cli import app
from mdp.errors import ProviderError
from mdp.providers.alpaca import AlpacaProvider, Credentials
from mdp.query import run_sql
from mdp.schema import Timeframe
from mdp.storage import BarStore, SeriesKey

SYMBOLS = ["AAPL", "MSFT", "SPY"]
RANGES = {
    Timeframe.DAY: (SYMBOLS, "2026-12-14", "2026-12-19"),
    Timeframe.MINUTE: (SYMBOLS[:1], "2026-12-17", "2026-12-18"),
}


def mdp(*args: str) -> str:
    print("$ mdp", *args)
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = app(list(args), standalone_mode=False) or 0
    if code:
        raise SystemExit(f"{output.getvalue()}FAILED with exit code {code}")
    return output.getvalue()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--feed", default="iex", choices=["iex", "sip"])
    feed = parser.parse_args().feed
    try:
        Credentials.load()
    except ProviderError:
        print("SKIPPED: no Alpaca keys in the environment or .env")
        return

    with tempfile.TemporaryDirectory() as folder:
        data = ["--data", str(Path(folder) / "data")]
        store = BarStore(Path(folder) / "data")
        sql = (
            "SELECT timeframe, symbol, count(*) AS bars, count(DISTINCT ts) AS distinct_ts, "
            "min(ts) AS first_ts, max(ts) AS last_ts FROM bars GROUP BY ALL ORDER BY ALL"
        )
        counts = []
        for extra in ([], [], ["--refresh"]):
            for timeframe, (symbols, start, end) in RANGES.items():
                selection = ["--symbols", ",".join(symbols), "--timeframe", timeframe.value]
                window = ["--start", start, "--end", end, "--feed", feed]
                print(mdp("update", "--provider", "alpaca", *selection, *window, *extra, *data))
            counts.append(run_sql(store, sql).to_pylist())
        if counts[0] != counts[1] or counts[0] != counts[2]:
            sys.exit("FAILED: a repeated update changed the row counts")
        if any(row["bars"] != row["distinct_ts"] for row in counts[0]):
            sys.exit("FAILED: duplicate rows")
        if len(counts[0]) != len(SYMBOLS) + 1:
            sys.exit("FAILED: a series is missing")
        print(mdp("check", *data, "--report-dir", str(Path(folder) / "reports")))
        print(mdp("query", "--sql", sql, *data))

        # The same minute bars again in pages of 100, to exercise real page tokens.
        symbols, start, end = RANGES[Timeframe.MINUTE]
        provider = AlpacaProvider(Credentials.load(), feed=feed, limit=100)
        window = (datetime.fromisoformat(f"{day}T00:00:00+00:00") for day in (start, end))
        pages = [page.bars for page in provider.fetch(symbols[0], Timeframe.MINUTE, *window)]
        stored = store.read(SeriesKey(provider.dataset, Timeframe.MINUTE, symbols[0]))
        if not pd.concat(pages, ignore_index=True).equals(stored):
            sys.exit("FAILED: small pages gave different bars")
        print(f"{len(pages)} pages of at most 100 bars gave the same {len(stored)} bars")
    print("PASSED")


if __name__ == "__main__":
    main()
