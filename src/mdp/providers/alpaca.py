"""Alpaca historical stock bars.

Written against https://docs.alpaca.markets/reference/stockbars (read on 2027-01-01):
`start` and `end` are both inclusive, `limit` is at most 10000 bars per page, bars are ordered by
time within a symbol, and `next_page_token` is null on the last page.

This module calls one read-only market data endpoint. There is no trading code in this package.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pandas as pd
from dotenv import dotenv_values

from mdp.errors import ProviderError, SchemaError
from mdp.providers.base import Page, last_closed
from mdp.providers.http import PacedClient
from mdp.schema import Timeframe, empty_bars, normalize

BASE_URL = "https://data.alpaca.markets"
BARS_PATH = "/v2/stocks/bars"
MAX_LIMIT = 10_000
FEEDS = ("sip", "iex", "otc", "boats", "bruce")
ADJUSTMENTS = ("raw", "split", "dividend", "spin-off", "all")
# The Basic plan allows 200 requests per minute and SIP data older than 15 minutes.
REQUESTS_PER_MINUTE = 180
PUBLICATION_DELAY = timedelta(minutes=15)

_NEW_YORK = ZoneInfo("America/New_York")
_TICK = timedelta(microseconds=1)
_FIELDS = {
    "t": "ts",
    "o": "open",
    "h": "high",
    "l": "low",
    "c": "close",
    "v": "volume",
    "n": "trade_count",
    "vw": "vwap",
}


@dataclass(frozen=True)
class Credentials:
    """API keys. The values are left out of repr so that they cannot reach a log."""

    key_id: str = field(repr=False)
    secret_key: str = field(repr=False)

    @classmethod
    def load(cls, env_file: Path = Path(".env")) -> Credentials:
        """Read keys from the environment, then from a local .env file."""
        values = {**dotenv_values(env_file), **os.environ}
        key_id = values.get("APCA_API_KEY_ID")
        secret_key = values.get("APCA_API_SECRET_KEY")
        if not key_id or not secret_key:
            raise ProviderError(
                "Alpaca keys not found. Copy .env.example to .env and set "
                "APCA_API_KEY_ID and APCA_API_SECRET_KEY."
            )
        return cls(key_id, secret_key)


class AlpacaProvider:
    """US equities, daily and one-minute bars."""

    def __init__(
        self,
        credentials: Credentials,
        feed: str = "sip",
        adjustment: str = "raw",
        limit: int = MAX_LIMIT,
        base_url: str = BASE_URL,
        requests_per_minute: int = REQUESTS_PER_MINUTE,
        transport: httpx.BaseTransport | None = None,
        http: PacedClient | None = None,
    ) -> None:
        if feed not in FEEDS:
            raise ProviderError(f"unknown feed {feed!r}; choose from {', '.join(FEEDS)}")
        if adjustment not in ADJUSTMENTS:
            raise ProviderError(
                f"unknown adjustment {adjustment!r}; choose from {', '.join(ADJUSTMENTS)}"
            )
        self._feed = feed
        self._adjustment = adjustment
        self._limit = limit
        self._http = http or PacedClient(
            httpx.Client(
                base_url=base_url,
                headers={
                    "APCA-API-KEY-ID": credentials.key_id,
                    "APCA-API-SECRET-KEY": credentials.secret_key,
                },
                timeout=30.0,
                transport=transport,
            ),
            requests_per_minute,
        )

    @property
    def dataset(self) -> str:
        return f"alpaca-{self._feed}-{self._adjustment}"

    @property
    def restates_history(self) -> bool:
        return self._adjustment != "raw"

    def available_until(self, timeframe: Timeframe, now: datetime) -> datetime:
        return last_closed(timeframe, now, PUBLICATION_DELAY, _NEW_YORK)

    def fetch(
        self, symbol: str, timeframe: Timeframe, start: datetime, end: datetime
    ) -> Iterator[Page]:
        params = {
            "symbols": symbol,
            "timeframe": timeframe.value,
            "start": _rfc3339(start),
            "end": _rfc3339(end - _TICK),  # The API includes `end`; this interface excludes it.
            "limit": str(self._limit),
            "adjustment": self._adjustment,
            "feed": self._feed,
            "sort": "asc",
        }
        covered = start
        while True:
            body = self._http.get_json(BARS_PATH, params)
            bars = parse_bars(body, symbol)
            token = body.get("next_page_token")
            if token is None:
                yield Page(bars, end)
                return
            if token == params.get("page_token"):
                raise ProviderError("the server returned the same page token twice")
            if len(bars):
                covered = bars["ts"].iloc[-1].to_pydatetime() + _TICK
            yield Page(bars, covered)
            params["page_token"] = str(token)


def parse_bars(body: Mapping[str, Any], symbol: str) -> pd.DataFrame:
    """Convert one response body to bars of `symbol`."""
    if "next_page_token" not in body or "bars" not in body:
        raise ProviderError("response lacks 'bars' or 'next_page_token'")
    by_symbol = body["bars"] or {}
    if set(by_symbol) - {symbol}:
        raise ProviderError(f"asked for {symbol}, received {sorted(by_symbol)}")
    rows = by_symbol.get(symbol) or []
    if not rows:
        return empty_bars()
    try:
        frame = pd.DataFrame(rows).rename(columns=_FIELDS)
        frame["ts"] = pd.to_datetime(frame["ts"], utc=True, format="ISO8601")
        return normalize(frame.assign(symbol=symbol))
    except (SchemaError, ValueError, KeyError, TypeError) as error:
        raise ProviderError(f"malformed bars for {symbol}: {error}") from error


def _rfc3339(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")
