"""Deterministic invented prices for tests and the offline demo. Nothing here is market data."""

from __future__ import annotations

import math
import random
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache

import pandas as pd

from mdp.calendars import exchange_tz, schedule
from mdp.schema import Timeframe, empty_bars, normalize

EPOCH = date(2022, 1, 1)


@lru_cache(maxsize=64)
def _daily_path(symbol: str, calendar: str, last_year: int) -> list[tuple[date, float, float]]:
    """Return (session, open, close). The path starts at EPOCH, so any window agrees with it."""
    rng = random.Random(f"{symbol}:daily")  # noqa: S311
    close = rng.uniform(40, 200)
    path = []
    for session in schedule(calendar, EPOCH, date(last_year, 12, 31)).index:
        open_ = close * math.exp(rng.gauss(0, 0.004))
        close = open_ * math.exp(rng.gauss(0.0002, 0.011))
        path.append((session.date(), round(open_, 2), round(close, 2)))
    return path


def daily_bars(symbol: str, first: date, last: date, calendar: str = "XNYS") -> pd.DataFrame:
    """Daily bars for sessions first..last, stamped with exchange-local midnight."""
    tz = exchange_tz(calendar)
    rows = []
    for session, open_, close in _daily_path(symbol, calendar, last.year):
        if not first <= session <= last:
            continue
        rng = random.Random(f"{symbol}:daily:{session}")  # noqa: S311
        high = round(max(open_, close) * (1 + abs(rng.gauss(0, 0.004))), 2)
        low = round(min(open_, close) * (1 - abs(rng.gauss(0, 0.004))), 2)
        ts = datetime(session.year, session.month, session.day, tzinfo=tz).astimezone(UTC)
        rows.append((ts, symbol, open_, high, low, close, rng.randint(500_000, 5_000_000)))
    return _frame(rows)


def minute_bars(symbol: str, first: date, last: date, calendar: str = "XNYS") -> pd.DataFrame:
    """One-minute bars for the regular session, walking from the daily open to the daily close."""
    sessions = schedule(calendar, first, last)
    rows = []
    for session, open_, close in _daily_path(symbol, calendar, last.year):
        if not first <= session <= last:
            continue
        rng = random.Random(f"{symbol}:minute:{session}")  # noqa: S311
        hours = sessions.loc[str(session)]
        begin = hours["open"].to_pydatetime().astimezone(UTC)
        count = int((hours["close"] - hours["open"]).total_seconds() // 60)
        noise = [0.0]
        for _ in range(count):
            noise.append(noise[-1] + rng.gauss(0, 0.0004))
        points = [
            (open_ + (close - open_) * i / count) * math.exp(noise[i] - noise[count] * i / count)
            for i in range(count + 1)
        ]
        for i in range(count):
            a, b = round(points[i], 2), round(points[i + 1], 2)
            high = round(max(a, b) + rng.choice((0, 0.01, 0.02)), 2)
            low = round(min(a, b) - rng.choice((0, 0.01, 0.02)), 2)
            ts = begin + timedelta(minutes=i)
            rows.append((ts, symbol, a, high, low, b, rng.randint(100, 20_000)))
    return _frame(rows)


def bars(symbol: str, timeframe: Timeframe, first: date, last: date) -> pd.DataFrame:
    make = daily_bars if timeframe is Timeframe.DAY else minute_bars
    return make(symbol, first, last)


def _frame(rows: list[tuple[datetime, str, float, float, float, float, int]]) -> pd.DataFrame:
    if not rows:
        return empty_bars()
    columns = ["ts", "symbol", "open", "high", "low", "close", "volume"]
    return normalize(pd.DataFrame(rows, columns=columns))
