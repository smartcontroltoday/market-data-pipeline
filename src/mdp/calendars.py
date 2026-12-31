"""Exchange calendar access."""

from __future__ import annotations

from datetime import date, timedelta
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

import exchange_calendars as xc
import pandas as pd

from mdp.errors import MdpError


@lru_cache(maxsize=32)
def _calendar(name: str, first_year: int, last_year: int) -> Any:  # noqa: ANN401
    try:
        return xc.get_calendar(name, start=f"{first_year}-01-01", end=f"{last_year}-12-31")
    except xc.errors.InvalidCalendarName as error:
        raise MdpError(f"unknown exchange calendar {name!r}") from error


def exchange_tz(name: str) -> ZoneInfo:
    return ZoneInfo(str(_calendar(name, 2024, 2024).tz))


def schedule(name: str, first: date, last: date) -> pd.DataFrame:
    """Return UTC `open` and `close` per session between two dates, both inclusive."""
    padded = first - timedelta(days=7), last + timedelta(days=7)
    calendar = _calendar(name, padded[0].year, padded[1].year)
    table: pd.DataFrame = calendar.schedule.loc[str(first) : str(last), ["open", "close"]]
    return table
