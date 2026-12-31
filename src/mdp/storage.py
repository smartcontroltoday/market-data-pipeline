"""Partitioned Parquet store and the checkpoint files that belong to it.

Layout under the data root:

    bars/dataset=D/timeframe=T/symbol=S/year=Y/bars.parquet
    state/dataset=D/timeframe=T/S.json
    locks/dataset=D/timeframe=T/S.lock
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from filelock import FileLock, Timeout

from mdp.errors import MdpError, SchemaError, StateError
from mdp.files import TMP_PREFIX, atomic_write, atomic_write_text
from mdp.intervals import Coverage, Interval
from mdp.schema import (
    STORAGE_COLUMNS,
    STORAGE_SCHEMA,
    Timeframe,
    check_dataset,
    check_symbol,
    empty_bars,
    normalize,
    utc,
)

FILE_NAME = "bars.parquet"


@dataclass(frozen=True, order=True)
class SeriesKey:
    """Identity of one stored series.

    The dataset names the source and everything that changes its numbers (feed, adjustment), so
    differently adjusted prices can never be merged into one series.
    """

    dataset: str
    timeframe: Timeframe
    symbol: str

    def __post_init__(self) -> None:
        check_dataset(self.dataset)
        check_symbol(self.symbol)

    @property
    def parent(self) -> Path:
        return Path(f"dataset={self.dataset}") / f"timeframe={self.timeframe.value}"

    def __str__(self) -> str:
        return f"{self.dataset}/{self.timeframe.value}/{self.symbol}"


@dataclass(frozen=True)
class WriteResult:
    """What an upsert did to the stored rows."""

    inserted: int = 0
    changed: int = 0
    unchanged: int = 0

    def __add__(self, other: WriteResult) -> WriteResult:
        return WriteResult(
            self.inserted + other.inserted,
            self.changed + other.changed,
            self.unchanged + other.unchanged,
        )


class BarStore:
    """Reads and writes bars. Rows are identified by (symbol, ts) within a series."""

    def __init__(self, root: Path) -> None:
        self.root = root

    @property
    def bars_dir(self) -> Path:
        return self.root / "bars"

    def series_dir(self, key: SeriesKey) -> Path:
        return self.bars_dir / key.parent / f"symbol={key.symbol}"

    def partitions(self, key: SeriesKey) -> list[Path]:
        return sorted(self.series_dir(key).glob(f"year=*/{FILE_NAME}"))

    def list_series(self) -> list[SeriesKey]:
        found: set[SeriesKey] = set()
        for path in self.bars_dir.glob(f"dataset=*/timeframe=*/symbol=*/year=*/{FILE_NAME}"):
            symbol, timeframe, dataset = (
                path.parents[level].name.partition("=")[2] for level in (1, 2, 3)
            )
            found.add(SeriesKey(dataset, Timeframe(timeframe), symbol))
        return sorted(found)

    def lock(self, key: SeriesKey) -> FileLock:
        """Return the writer lock. The operating system releases it when a process dies."""
        path = self.root / "locks" / key.parent / f"{key.symbol}.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        return FileLock(path, timeout=0)

    def read(self, key: SeriesKey) -> pd.DataFrame:
        """Read a series as stored, without hiding duplicates that were put there by hand."""
        frames = [_read_file(path) for path in self.partitions(key)]
        if not frames:
            return empty_bars()
        return normalize(pd.concat(frames, ignore_index=True))

    def first_ts(self, key: SeriesKey) -> datetime | None:
        partitions = self.partitions(key)
        if not partitions:
            return None
        first: datetime = _read_file(partitions[0])["ts"].min().to_pydatetime()
        return first

    def upsert(self, key: SeriesKey, bars: pd.DataFrame) -> WriteResult:
        """Merge bars into the store; an incoming row replaces a stored row with the same ts."""
        bars = _for_series(key, bars)
        total = WriteResult()
        for year, chunk in bars.groupby(bars["ts"].dt.year):
            path = self._partition(key, year)
            old = _read_file(path) if path.exists() else empty_bars()
            merged = pd.concat([old, chunk], ignore_index=True) if len(old) else chunk
            merged = merged.drop_duplicates("ts", keep="last").sort_values("ts", ignore_index=True)
            result = _compare(old, chunk)
            total += result
            if result.inserted or result.changed or len(merged) != len(old):
                _write_file(path, merged)
        return total

    def replace(self, key: SeriesKey, bars: pd.DataFrame) -> None:
        """Make `bars` the whole content of a series. Used for derived data that is rebuilt."""
        bars = _for_series(key, bars)
        keep: set[Path] = set()
        for year, chunk in bars.groupby(bars["ts"].dt.year):
            path = self._partition(key, year)
            _write_file(path, chunk)
            keep.add(path)
        for path in self.partitions(key):
            if path not in keep:
                path.unlink()

    def _partition(self, key: SeriesKey, year: object) -> Path:
        return self.series_dir(key) / f"year={year}" / FILE_NAME


class StateStore:
    """Checkpoint per series: the coverage that is known to be in the store."""

    def __init__(self, root: Path) -> None:
        self.root = root / "state"

    def path(self, key: SeriesKey) -> Path:
        return self.root / key.parent / f"{key.symbol}.json"

    def load(self, key: SeriesKey) -> Coverage:
        path = self.path(key)
        if not path.exists():
            return Coverage()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return Coverage(
                Interval(utc(datetime.fromisoformat(a)), utc(datetime.fromisoformat(b)))
                for a, b in raw["coverage"]
            )
        except (ValueError, KeyError, TypeError, SchemaError) as error:
            raise StateError(
                f"cannot read checkpoint {path}: {error}. "
                "Deleting it is safe: the range is downloaded again and merged."
            ) from error

    def save(self, key: SeriesKey, coverage: Coverage) -> None:
        intervals = [[i.start.isoformat(), i.end.isoformat()] for i in coverage.intervals]
        text = json.dumps({"version": 1, "coverage": intervals}, indent=2) + "\n"
        atomic_write_text(self.path(key), text)


def lock_error(key: SeriesKey, error: Timeout) -> MdpError:
    return MdpError(f"{key} is being updated by another process ({error.lock_file})")


def _for_series(key: SeriesKey, bars: pd.DataFrame) -> pd.DataFrame:
    bars = normalize(bars)
    foreign = set(bars["symbol"].unique()) - {key.symbol}
    if foreign:
        raise SchemaError(f"bars for {sorted(foreign)} cannot be written to {key}")
    if bars["ts"].duplicated().any():
        raise SchemaError(f"incoming bars for {key} contain duplicate timestamps")
    return bars


def _compare(old: pd.DataFrame, new: pd.DataFrame) -> WriteResult:
    # Stored duplicates (possible only after manual edits) must not break the row alignment.
    before = old.drop_duplicates("ts", keep="last").set_index("ts")
    after = new.set_index("ts")
    common = after.index.intersection(before.index)
    left, right = before.loc[common], after.loc[common]
    same = ((left == right) | (left.isna() & right.isna())).fillna(False).all(axis=1)
    unchanged = int(same.sum())
    return WriteResult(len(after) - len(common), len(common) - unchanged, unchanged)


def _read_file(path: Path) -> pd.DataFrame:
    # ParquetFile reads this one file; read_table would also add the hive partition columns.
    with pq.ParquetFile(path) as source:
        frame: pd.DataFrame = source.read().to_pandas()
    return normalize(frame)


def _write_file(path: Path, bars: pd.DataFrame) -> None:
    table = pa.Table.from_pandas(
        bars[STORAGE_COLUMNS], schema=STORAGE_SCHEMA, preserve_index=False
    ).replace_schema_metadata(None)
    if path.parent.exists():
        for leftover in path.parent.glob(f"{TMP_PREFIX}*"):
            leftover.unlink(missing_ok=True)
    atomic_write(path, lambda tmp: pq.write_table(table, tmp, compression="zstd"))
