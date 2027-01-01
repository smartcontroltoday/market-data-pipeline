"""Generic CSV import for vendor exports, one file per symbol (for example ESH24.csv)."""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from mdp.errors import CsvFormatError, SchemaError
from mdp.providers.base import Page
from mdp.schema import CONTRACT_COLUMNS, Timeframe, check_dataset, check_symbol, normalize

log = logging.getLogger(__name__)

_ALIASES = {
    "ts": ("ts", "timestamp", "datetime", "date", "time"),
    "open": ("open", "o"),
    "high": ("high", "h"),
    "low": ("low", "l"),
    "close": ("close", "c", "last", "settle"),
    "volume": ("volume", "vol", "v"),
}


class BarLabel(StrEnum):
    """Whether the file stamps a bar with the start or the end of its interval."""

    OPEN = "open"
    CLOSE = "close"


@dataclass(frozen=True)
class CsvFormat:
    """How to read an export. Nothing about time is inferred, because a wrong guess is silent.

    `tz` applies to timestamps without a UTC offset. `columns` maps bar fields to header names
    where the names are not recognised.
    """

    tz: ZoneInfo
    timeframe: Timeframe
    columns: Mapping[str, str] = field(default_factory=dict)
    time_format: str | None = None
    label: BarLabel = BarLabel.OPEN


def load_csv(path: Path, symbol: str, fmt: CsvFormat) -> pd.DataFrame:
    """Read one file. Duplicate and inconsistent rows are kept, so they can be reported."""
    try:
        raw = pd.read_csv(path, dtype=str, skipinitialspace=True)
    except (OSError, ValueError) as error:
        raise CsvFormatError(f"cannot read {path}: {error}") from error
    names = _match_columns(path, [str(name) for name in raw.columns], fmt.columns)
    if raw.empty:
        raise CsvFormatError(f"{path} contains no rows")
    frame = pd.DataFrame({"ts": _parse_time(path, raw[names["ts"]], fmt), "symbol": symbol})
    for column in CONTRACT_COLUMNS[2:]:
        numbers = pd.to_numeric(raw[names[column]], errors="coerce")
        if numbers.isna().any():
            row = int(numbers.isna().to_numpy().argmax())
            raise CsvFormatError(
                f"{path} line {row + 2}: {column} is {raw[names[column]].iloc[row]!r}, not a number"
            )
        frame[column] = numbers
    try:
        return normalize(frame)
    except SchemaError as error:
        raise CsvFormatError(f"{path}: {error}") from error


def drop_repeated_rows(bars: pd.DataFrame, source: str) -> pd.DataFrame:
    """Remove rows repeated in full; refuse two different bars for one timestamp."""
    unique = bars.drop_duplicates(ignore_index=True)
    conflicts = unique.loc[unique["ts"].duplicated(), "ts"]
    if len(conflicts):
        raise CsvFormatError(
            f"{source}: {len(conflicts)} timestamps have different bars, "
            f"first {conflicts.iloc[0]}. "
            "Run `mdp check --csv` for a full report and fix the export."
        )
    if len(unique) < len(bars):
        log.warning("%s: dropped %d repeated rows", source, len(bars) - len(unique))
    return unique


class CsvProvider:
    """Serves a directory of CSV files through the provider interface.

    A file can be replaced by a corrected export at any time and reading it is cheap, so every
    update reads the whole file instead of trusting a checkpoint.
    """

    restates_history = True

    def __init__(self, directory: Path, dataset: str, fmt: CsvFormat) -> None:
        if not directory.is_dir():
            raise CsvFormatError(f"{directory} is not a directory")
        self.dataset = check_dataset(dataset)
        self._directory = directory
        self._format = fmt

    def symbols(self) -> list[str]:
        return [check_symbol(path.stem) for path in sorted(self._directory.glob("*.csv"))]

    def available_until(self, timeframe: Timeframe, now: datetime) -> datetime:
        # The file is the authority on what is final; there is no publication delay to model.
        return datetime(2200, 1, 1, tzinfo=UTC)

    def fetch(
        self, symbol: str, timeframe: Timeframe, start: datetime, end: datetime
    ) -> Iterator[Page]:
        if timeframe is not self._format.timeframe:
            raise CsvFormatError(f"files hold {self._format.timeframe} bars, not {timeframe}")
        path = self._directory / f"{check_symbol(symbol)}.csv"
        bars = drop_repeated_rows(load_csv(path, symbol, self._format), str(path))
        yield Page(bars[(bars["ts"] >= start) & (bars["ts"] < end)], end)


def _match_columns(path: Path, header: list[str], explicit: Mapping[str, str]) -> dict[str, str]:
    unknown = set(explicit) - set(_ALIASES)
    if unknown:
        raise CsvFormatError(f"unknown bar fields in column mapping: {sorted(unknown)}")
    by_name = {name.strip().lower(): name for name in header}
    result = {}
    for column, aliases in _ALIASES.items():
        if column in explicit:
            if explicit[column] not in header:
                raise CsvFormatError(f"{path} has no column {explicit[column]!r}")
            result[column] = explicit[column]
            continue
        matches = [by_name[alias] for alias in aliases if alias in by_name]
        if len(matches) != 1:
            found = f"several candidates {matches}" if matches else f"none in header {header}"
            raise CsvFormatError(f"{path}: need one column for {column!r}, found {found}")
        result[column] = matches[0]
    return result


def _parse_time(path: Path, text: pd.Series[str], fmt: CsvFormat) -> pd.Series[pd.Timestamp]:
    aware = bool(text.str.contains(r"(?:Z|[+-]\d{2}:?\d{2})$", regex=True).fillna(False).all())
    try:
        parsed = pd.to_datetime(text, format=fmt.time_format or "ISO8601", utc=aware)
        if not aware:
            # Local times that a clock change skips or repeats raise instead of being guessed.
            parsed = parsed.dt.tz_localize(fmt.tz, ambiguous="raise", nonexistent="raise")
    except (ValueError, TypeError, AttributeError) as error:
        raise CsvFormatError(f"{path}: cannot interpret timestamps: {error}") from error
    if fmt.label is BarLabel.CLOSE and fmt.timeframe is Timeframe.MINUTE:
        parsed = parsed - fmt.timeframe.delta
    result: pd.Series[pd.Timestamp] = parsed
    return result
