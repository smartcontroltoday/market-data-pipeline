"""Writes the invented CSV exports used by the demo, the tests and the examples directory."""

from __future__ import annotations

import csv
import math
import random
from datetime import date, timedelta
from pathlib import Path

from mdp import synthetic
from mdp.calendars import schedule

ROOT = "ZZ"  # Not a real product.
CONTRACTS = {
    "ZZH24": date(2024, 3, 15),
    "ZZM24": date(2024, 6, 21),
    "ZZU24": date(2024, 9, 20),
}
FUTURES_START, FUTURES_END = date(2024, 1, 2), date(2024, 8, 30)

type Row = list[object]


def futures_rows(symbol: str) -> list[Row]:
    """Daily bars of one contract: a shared price path, a contract premium, volume that moves on."""
    expiry = CONTRACTS[symbol]
    position = list(CONTRACTS).index(symbol)
    previous = [date(2023, 12, 15), *CONTRACTS.values()][position]
    rows: list[Row] = []
    path = random.Random("ZZ:path")  # noqa: S311
    own = random.Random(symbol)  # noqa: S311
    price = 4000.0
    for session in schedule("CMES", FUTURES_START, FUTURES_END).index:
        day = session.date()
        open_ = price * math.exp(path.gauss(0, 0.002))
        price = close = open_ * math.exp(path.gauss(0.0003, 0.008))
        spread = own.uniform(2, 15)
        if day > expiry or day < previous - timedelta(days=30):
            continue
        premium = 40.0 * position
        # The new contract overtakes the old one about eleven days before the old one expires.
        share = 1 / (1 + math.exp(-(day - (previous - timedelta(days=11))).days / 2))
        fade = 1 / (1 + math.exp((day - (expiry - timedelta(days=11))).days / 2))
        volume = int(1_000_000 * share * fade * own.uniform(0.95, 1.05))
        a, b = _quarter(open_ + premium), _quarter(close + premium)
        rows.append([day, a, _quarter(max(a, b) + spread), _quarter(min(a, b) - spread), b, volume])
    return rows


def write_futures(directory: Path) -> None:
    """Write contracts.csv and one export per contract."""
    _write(
        directory / "contracts.csv",
        ["root", "symbol", "expiry"],
        [[ROOT, symbol, expiry] for symbol, expiry in CONTRACTS.items()],
    )
    for symbol in CONTRACTS:
        header = ["Date", "Open", "High", "Low", "Last", "Volume"]
        _write(directory / "bars" / f"{symbol}.csv", header, futures_rows(symbol))


def write_defective(directory: Path) -> Path:
    """Write a daily export with one defect of each kind that the quality checks look for."""
    bars = synthetic.daily_bars("SYNX", date(2024, 1, 2), date(2024, 4, 30))
    rows: list[Row] = [
        [f"{ts:%Y-%m-%d}", *values]
        for ts, *values in bars[["ts", "open", "high", "low", "close", "volume"]].itertuples(
            index=False
        )
    ]
    rows[10][2], rows[10][3] = rows[10][3], rows[10][2]  # high and low swapped
    for column in range(1, 5):
        value = rows[50][column]
        assert isinstance(value, float)  # noqa: S101
        rows[50][column] = round(value * 10, 2)  # misplaced decimal point
    rows[60][0] = "2024-03-30"  # a Saturday instead of Thursday 2024-03-28
    del rows[30:33]  # three sessions missing
    rows.insert(21, list(rows[20]))  # repeated row
    path = directory / "SYNX.csv"
    _write(path, ["Date", "Open", "High", "Low", "Close", "Volume"], rows)
    return path


def write_all(directory: Path) -> None:
    write_futures(directory / "futures")
    write_defective(directory / "defects")


def _quarter(price: float) -> float:
    return round(price * 4) / 4


def _write(path: Path, header: list[str], rows: list[Row]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)
