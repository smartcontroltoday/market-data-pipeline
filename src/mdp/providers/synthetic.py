"""Offline provider that serves invented bars in pages, like a remote API would."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from mdp import synthetic
from mdp.providers.base import Page, last_closed
from mdp.schema import Timeframe

_NEW_YORK = ZoneInfo("America/New_York")


class SyntheticProvider:
    """Invented XNYS bars; the same request always returns the same numbers."""

    dataset = "synthetic"
    restates_history = False

    def __init__(self, page_size: int = 1000) -> None:
        self.page_size = page_size

    def available_until(self, timeframe: Timeframe, now: datetime) -> datetime:
        return last_closed(timeframe, now, timedelta(minutes=15), _NEW_YORK)

    def fetch(
        self, symbol: str, timeframe: Timeframe, start: datetime, end: datetime
    ) -> Iterator[Page]:
        first, last = start.astimezone(_NEW_YORK).date(), end.astimezone(_NEW_YORK).date()
        bars = synthetic.bars(symbol, timeframe, first, last)
        bars = bars[(bars["ts"] >= start) & (bars["ts"] < end)].reset_index(drop=True)
        for offset in range(0, max(len(bars), 1), self.page_size):
            page = bars.iloc[offset : offset + self.page_size]
            if offset + self.page_size >= len(bars):
                yield Page(page, end)
            else:
                yield Page(page, page["ts"].iloc[-1].to_pydatetime() + timedelta(microseconds=1))
