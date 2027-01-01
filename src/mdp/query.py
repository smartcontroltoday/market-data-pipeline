"""DuckDB queries over the Parquet store and export in the Bars contract format."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from mdp.errors import QueryError, SchemaError
from mdp.files import atomic_write
from mdp.schema import CONTRACT_COLUMNS, CONTRACT_SCHEMA, Timeframe, normalize
from mdp.storage import FILE_NAME, BarStore


def connect(store: BarStore) -> duckdb.DuckDBPyConnection:
    """Open an in-memory DuckDB with a view `bars` over all stored series."""
    if not store.list_series():
        raise QueryError(f"no bars stored under {store.root}")
    pattern = store.bars_dir / "dataset=*" / "timeframe=*" / "symbol=*" / "year=*" / FILE_NAME
    literal = str(pattern).replace("'", "''")
    connection = duckdb.connect()
    connection.execute("SET TimeZone = 'UTC'")
    # Explicit partition types: otherwise a numeric ticker such as 600519 is read as an integer.
    connection.execute(
        f"CREATE VIEW bars AS SELECT * FROM read_parquet('{literal}', hive_partitioning = true, "  # noqa: S608
        "hive_types = {'dataset': VARCHAR, 'timeframe': VARCHAR, 'symbol': VARCHAR, "
        "'year': INTEGER})"
    )
    return connection


def run_sql(store: BarStore, sql: str) -> pa.Table:
    """Run any SELECT against the view `bars`."""
    with connect(store) as connection:
        try:
            result = connection.sql(sql)
            if result is None:
                raise QueryError("the statement returns no rows; use a SELECT")
            return result.to_arrow_table()
        except duckdb.Error as error:
            raise QueryError(str(error)) from error


def select_bars(
    store: BarStore,
    dataset: str,
    timeframe: Timeframe,
    symbols: Sequence[str] = (),
    start: datetime | None = None,
    end: datetime | None = None,
) -> pa.Table:
    """Return contract columns for start <= ts < end, sorted by symbol and ts."""
    conditions = ["dataset = ?", "timeframe = ?"]
    values: list[object] = [dataset, timeframe.value]
    if symbols:
        conditions.append(f"symbol IN ({', '.join('?' * len(symbols))})")
        values += symbols
    if start is not None:
        conditions.append("ts >= ?")
        values.append(start)
    if end is not None:
        conditions.append("ts < ?")
        values.append(end)
    sql = (
        f"SELECT {', '.join(CONTRACT_COLUMNS)} FROM bars "  # noqa: S608
        f"WHERE {' AND '.join(conditions)} ORDER BY symbol, ts"
    )
    with connect(store) as connection:
        return connection.sql(sql, params=values).to_arrow_table()


def write_bars(table: pa.Table, path: Path) -> int:
    """Write a result as Bars contract Parquet or CSV, chosen by the file suffix.

    The result must have the seven contract columns (others are dropped) and one row per
    (symbol, ts). The second rule catches SQL that mixes datasets or timeframes.
    """
    missing = [name for name in CONTRACT_COLUMNS if name not in table.column_names]
    if missing:
        raise QueryError(f"cannot export as bars: the result lacks {', '.join(missing)}")
    if not table.num_rows:
        raise QueryError("nothing to export: the query returned no bars")
    try:
        bars = normalize(table.select(CONTRACT_COLUMNS).to_pandas())[CONTRACT_COLUMNS]
    except (SchemaError, ValueError, TypeError) as error:
        raise QueryError(f"cannot export as bars: {error}") from error
    if bars.duplicated(["symbol", "ts"]).any():
        raise QueryError(
            "cannot export as bars: several rows share symbol and ts; "
            "restrict the query to one dataset and one timeframe"
        )
    if path.suffix == ".parquet":
        contract = pa.Table.from_pandas(bars, schema=CONTRACT_SCHEMA, preserve_index=False)
        contract = contract.replace_schema_metadata(None)
        atomic_write(path, lambda tmp: pq.write_table(contract, tmp, compression="zstd"))
    elif path.suffix == ".csv":
        text = bars.assign(ts=bars["ts"].dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
        atomic_write(path, lambda tmp: text.to_csv(tmp, index=False, lineterminator="\n"))
    else:
        raise QueryError(f"unknown output type {path.suffix!r}; use .parquet or .csv")
    return len(bars)
