"""Incremental update with checkpoints.

Order of operations for each page: write the bars, then record the coverage. A crash between the
two repeats that page on the next run, and the upsert makes the repetition harmless. The opposite
order would lose the page for good.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import pandas as pd
from filelock import Timeout

from mdp.errors import ProviderError
from mdp.intervals import Coverage
from mdp.providers.base import Page, Provider
from mdp.schema import Timeframe, utc
from mdp.storage import BarStore, SeriesKey, StateStore, WriteResult, lock_error


@dataclass(frozen=True)
class UpdateResult:
    """Outcome of updating one series."""

    key: SeriesKey
    pages: int
    rows: WriteResult


def update_series(
    provider: Provider,
    store: BarStore,
    state: StateStore,
    symbol: str,
    timeframe: Timeframe,
    start: datetime,
    end: datetime | None,
    now: datetime,
    refresh: bool = False,
) -> UpdateResult:
    """Download the missing part of [start, end) and merge it into the store.

    `refresh` ignores the checkpoint and reads the range again, for example after the provider
    corrected old bars or after stored files were deleted.
    """
    key = SeriesKey(provider.dataset, timeframe, symbol)
    limit = provider.available_until(timeframe, utc(now))
    start = utc(start)
    end = limit if end is None else min(utc(end), limit)
    try:
        with store.lock(key):
            if provider.restates_history:
                return _update_restating(provider, store, key, start, end)
            return _update_incremental(provider, store, state, key, start, end, refresh)
    except Timeout as error:
        raise lock_error(key, error) from error


def _update_incremental(
    provider: Provider,
    store: BarStore,
    state: StateStore,
    key: SeriesKey,
    start: datetime,
    end: datetime,
    refresh: bool,
) -> UpdateResult:
    coverage = Coverage() if refresh else state.load(key)
    pages, rows = 0, WriteResult()
    for gap in coverage.missing(start, end):
        cursor = gap.start
        for page in provider.fetch(key.symbol, key.timeframe, gap.start, gap.end):
            _check_page(key, page, cursor, gap.end)
            rows += store.upsert(key, page.bars)
            pages += 1
            if page.covered_until > cursor:
                coverage = coverage.add(cursor, page.covered_until)
                state.save(key, coverage)
                cursor = page.covered_until
        if cursor != gap.end:
            raise ProviderError(f"{key}: provider stopped at {cursor} before {gap.end}")
    return UpdateResult(key, pages, rows)


def _update_restating(
    provider: Provider, store: BarStore, key: SeriesKey, start: datetime, end: datetime
) -> UpdateResult:
    """Read everything first and write once.

    Adjusted prices change backwards after a split or dividend. Resuming half way could join two
    different adjustments, so an interrupted run writes nothing and the next run starts over.
    """
    stored = store.first_ts(key)
    if stored is not None:
        start = min(start, stored)
    pages: list[Page] = []
    cursor = start
    if start < end:
        for page in provider.fetch(key.symbol, key.timeframe, start, end):
            _check_page(key, page, cursor, end)
            cursor = page.covered_until
            pages.append(page)
        if cursor != end:
            raise ProviderError(f"{key}: provider stopped at {cursor} before {end}")
    frames = [page.bars for page in pages if len(page.bars)]
    rows = store.upsert(key, pd.concat(frames, ignore_index=True)) if frames else WriteResult()
    return UpdateResult(key, len(pages), rows)


def _check_page(key: SeriesKey, page: Page, cursor: datetime, end: datetime) -> None:
    """Refuse pages that would make the checkpoint claim something untrue."""
    if not cursor <= page.covered_until <= end:
        raise ProviderError(f"{key}: page covers until {page.covered_until}, outside the request")
    if page.bars.empty:
        return
    first, last = page.bars["ts"].min(), page.bars["ts"].max()
    if first < cursor or last >= page.covered_until:
        raise ProviderError(f"{key}: page has bars {first}..{last} outside {cursor}..{end}")
