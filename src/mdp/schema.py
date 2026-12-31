"""Bar schema shared by every module.

Prices are float64: this is vectorised research data, not order or position accounting.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from enum import StrEnum

import pandas as pd
import pyarrow as pa

from mdp.errors import SchemaError

CONTRACT_COLUMNS = ["ts", "symbol", "open", "high", "low", "close", "volume"]
PRICE_COLUMNS = ["open", "high", "low", "close"]
STORAGE_COLUMNS = [*CONTRACT_COLUMNS, "trade_count", "vwap"]

STORAGE_SCHEMA = pa.schema(
    [
        pa.field("ts", pa.timestamp("us", tz="UTC"), nullable=False),
        pa.field("symbol", pa.string(), nullable=False),
        pa.field("open", pa.float64(), nullable=False),
        pa.field("high", pa.float64(), nullable=False),
        pa.field("low", pa.float64(), nullable=False),
        pa.field("close", pa.float64(), nullable=False),
        pa.field("volume", pa.int64(), nullable=False),
        pa.field("trade_count", pa.int64(), nullable=True),
        pa.field("vwap", pa.float64(), nullable=True),
    ]
)
CONTRACT_SCHEMA = pa.schema([STORAGE_SCHEMA.field(name) for name in CONTRACT_COLUMNS])

_DTYPES = {
    "ts": "datetime64[us, UTC]",
    "symbol": "str",
    "open": "float64",
    "high": "float64",
    "low": "float64",
    "close": "float64",
    "volume": "int64",
    "trade_count": "Int64",
    "vwap": "float64",
}

# Upper case only: symbols become directory names, and macOS and Windows ignore case there.
_SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9._-]{0,31}")
_DATASET = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


class Timeframe(StrEnum):
    """Supported bar sizes."""

    DAY = "1Day"
    MINUTE = "1Min"

    @property
    def delta(self) -> timedelta:
        return timedelta(days=1) if self is Timeframe.DAY else timedelta(minutes=1)


def check_symbol(symbol: str) -> str:
    if not _SYMBOL.fullmatch(symbol):
        raise SchemaError(f"invalid symbol {symbol!r}: use A-Z, 0-9, '.', '_' and '-'")
    return symbol


def check_dataset(dataset: str) -> str:
    if not _DATASET.fullmatch(dataset):
        raise SchemaError(f"invalid dataset name {dataset!r}: use a-z, 0-9, '_' and '-'")
    return dataset


def utc(value: datetime) -> datetime:
    """Convert an aware datetime to UTC; refuse a naive one instead of guessing its zone."""
    if value.tzinfo is None:
        raise SchemaError(f"timestamp {value.isoformat()} has no timezone")
    return value.astimezone(UTC)


def empty_bars() -> pd.DataFrame:
    return pd.DataFrame({name: pd.Series(dtype=dtype) for name, dtype in _DTYPES.items()})


def normalize(bars: pd.DataFrame) -> pd.DataFrame:
    """Return bars with exactly the storage columns and dtypes, sorted by symbol and ts.

    Only representation is enforced here. Implausible but representable values (high below low,
    duplicates) pass through, because reporting them is the job of the quality checks.
    """
    missing = [name for name in CONTRACT_COLUMNS if name not in bars.columns]
    if missing:
        raise SchemaError(f"missing columns: {', '.join(missing)}")
    if bars.empty:
        return empty_bars()
    if not isinstance(bars["ts"].dtype, pd.DatetimeTZDtype):
        raise SchemaError("ts must be timezone-aware")
    if bars[CONTRACT_COLUMNS].isna().any(axis=None):
        raise SchemaError("required columns contain missing values")
    volume = pd.to_numeric(bars["volume"])
    if (volume % 1 != 0).any():
        raise SchemaError("volume must be a whole number")
    result = bars.reindex(columns=STORAGE_COLUMNS)
    result = result.assign(ts=result["ts"].dt.tz_convert("UTC")).astype(_DTYPES)
    prices = result[PRICE_COLUMNS]
    if prices.isin([float("inf"), float("-inf")]).any(axis=None):
        raise SchemaError("prices must be finite")
    return result.sort_values(["symbol", "ts"], kind="stable", ignore_index=True)
