"""Provider interface."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

import pandas as pd

from mdp.schema import Timeframe


@dataclass(frozen=True)
class Page:
    """One unit of progress.

    `covered_until` is a promise by the provider: every bar of the request with
    ts < covered_until is in this page or in an earlier one. Checkpoints rely on it.
    """

    bars: pd.DataFrame
    covered_until: datetime


class Provider(Protocol):
    """A source of historical bars. Adding a source means implementing these four members."""

    @property
    def dataset(self) -> str:
        """Dataset name; it must differ whenever the returned numbers would differ."""
        ...

    @property
    def restates_history(self) -> bool:
        """True if old bars can change later, so every update must read the whole range again."""
        ...

    def available_until(self, timeframe: Timeframe, now: datetime) -> datetime:
        """Return the exclusive end of the range that holds only closed, published bars."""
        ...

    def fetch(
        self, symbol: str, timeframe: Timeframe, start: datetime, end: datetime
    ) -> Iterator[Page]:
        """Yield pages with start <= ts < end in ascending time order."""
        ...


def last_closed(timeframe: Timeframe, now: datetime, delay: timedelta, tz: ZoneInfo) -> datetime:
    """Return the exclusive end of closed bars, given a publication delay.

    A daily bar counts as closed when its calendar day is over in the exchange timezone, which
    also leaves time for after-hours trades to be included.
    """
    known = now - delay
    if timeframe is Timeframe.DAY:
        midnight = known.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
        return midnight.astimezone(now.tzinfo)
    return known.replace(second=0, microsecond=0)
