"""Command line interface.

Exit codes: 0 success, 1 `check` found problems, 2 the command failed or was used wrongly.
"""

from __future__ import annotations

import functools
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import typer
from filelock import Timeout

from mdp.continuous import Adjust, RollConfig, RollRule, build_continuous, read_contracts
from mdp.errors import MdpError
from mdp.files import atomic_write_text
from mdp.providers.alpaca import AlpacaProvider, Credentials
from mdp.providers.base import Provider
from mdp.providers.csv_files import BarLabel, CsvFormat, CsvProvider, load_csv
from mdp.providers.synthetic import SyntheticProvider
from mdp.quality import QualityConfig, Severity, check_bars
from mdp.query import run_sql, select_bars, write_bars
from mdp.report import QualityReport, SeriesReport
from mdp.schema import Timeframe
from mdp.storage import BarStore, SeriesKey, StateStore, lock_error
from mdp.update import update_series

app = typer.Typer(no_args_is_help=True, add_completion=False, pretty_exceptions_enable=False)


class Source(StrEnum):
    """Available providers."""

    ALPACA = "alpaca"
    CSV = "csv"
    SYNTHETIC = "synthetic"


class FailOn(StrEnum):
    """Lowest severity that makes `check` exit with code 1."""

    ERROR = "error"
    WARNING = "warning"
    NEVER = "never"


def _parse_time(text: str) -> datetime:
    try:
        value = datetime.fromisoformat(text)
    except ValueError as error:
        raise typer.BadParameter(f"{text!r} is not an ISO date or time") from error
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _parse_zone(text: str) -> ZoneInfo:
    try:
        return ZoneInfo(text)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise typer.BadParameter(f"unknown timezone {text!r}") from error


DataDir = Annotated[Path, typer.Option("--data", help="Root directory of the store.")]
Start = Annotated[
    datetime | None,
    typer.Option(
        parser=_parse_time, metavar="TIME", help="Inclusive; UTC unless it has an offset."
    ),
]
End = Annotated[
    datetime | None,
    typer.Option(
        parser=_parse_time, metavar="TIME", help="Exclusive; UTC unless it has an offset."
    ),
]
Zone = Annotated[
    ZoneInfo | None,
    typer.Option(parser=_parse_zone, metavar="ZONE", help="CSV: zone of times without an offset."),
]
Columns = Annotated[
    list[str] | None,
    typer.Option(
        "--column", metavar="FIELD=HEADER", help="CSV: column mapping, e.g. close=Settle."
    ),
]
TimeFormat = Annotated[str | None, typer.Option(help="CSV: strptime format if not ISO 8601.")]
Label = Annotated[BarLabel, typer.Option(help="CSV: does a 1Min stamp mark bar open or close?")]


def _report_errors[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    @functools.wraps(function)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return function(*args, **kwargs)
        except MdpError as error:
            typer.echo(f"error: {error}", err=True)
            raise typer.Exit(2) from error

    return wrapper


@app.callback()
def main(
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Log every request.")] = False,
) -> None:
    """Market data pipeline: download, check and query OHLCV bars."""
    logging.basicConfig(
        level=logging.INFO if verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )


@app.command()
@_report_errors
def update(
    provider: Annotated[Source, typer.Option(help="Data source.")],
    symbols: Annotated[
        str | None, typer.Option(help="Comma-separated. CSV default: every file.")
    ] = None,
    timeframe: Annotated[Timeframe, typer.Option()] = Timeframe.DAY,
    start: Start = None,
    end: End = None,
    data: DataDir = Path("data"),
    refresh: Annotated[
        bool, typer.Option("--refresh", help="Ignore checkpoints and read the range again.")
    ] = False,
    feed: Annotated[str, typer.Option(help="Alpaca: sip, iex, otc, boats or bruce.")] = "sip",
    adjustment: Annotated[
        str, typer.Option(help="Alpaca: raw, split, dividend, spin-off or all.")
    ] = "raw",
    rate_limit: Annotated[
        int, typer.Option(min=1, help="Alpaca: requests per minute (Basic plan allows 200).")
    ] = 180,
    path: Annotated[
        Path | None, typer.Option(help="CSV: directory with one SYMBOL.csv per symbol.")
    ] = None,
    dataset: Annotated[str, typer.Option(help="CSV: dataset name.")] = "csv",
    tz: Zone = None,
    column: Columns = None,
    time_format: TimeFormat = None,
    label: Label = BarLabel.OPEN,
) -> None:
    """Download what is missing. Safe to repeat and to interrupt."""
    names = [name.strip() for name in (symbols or "").split(",") if name.strip()]
    source: Provider
    if provider is Source.CSV:
        if path is None:
            raise typer.BadParameter("--provider csv needs --path")
        source = CsvProvider(path, dataset, _csv_format(timeframe, tz, column, time_format, label))
        names = names or source.symbols()
        start = start or datetime(1900, 1, 1, tzinfo=UTC)
    elif provider is Source.ALPACA:
        source = AlpacaProvider(
            Credentials.load(), feed, adjustment, requests_per_minute=rate_limit
        )
    else:
        source = SyntheticProvider()
    if not names:
        raise typer.BadParameter("no symbols given")
    if start is None:
        raise typer.BadParameter("--start is required")

    store, state = BarStore(data), StateStore(data)
    now = datetime.now(UTC)
    for name in names:
        result = update_series(source, store, state, name, timeframe, start, end, now, refresh)
        rows = result.rows
        typer.echo(
            f"{result.key}: {result.pages} pages, {rows.inserted} new, {rows.changed} changed, "
            f"{rows.unchanged} unchanged"
        )
        if not store.partitions(result.key):
            typer.echo(f"warning: no bars for {name}; check the symbol and the range", err=True)


@app.command()
@_report_errors
def check(
    data: DataDir = Path("data"),
    dataset: Annotated[str | None, typer.Option(help="Only this dataset.")] = None,
    timeframe: Annotated[
        Timeframe | None, typer.Option(help="Only this timeframe; with --csv: of the file.")
    ] = None,
    symbols: Annotated[str | None, typer.Option(help="Only these, comma-separated.")] = None,
    csv: Annotated[
        Path | None, typer.Option(help="Check this export instead of the store.")
    ] = None,
    tz: Zone = None,
    column: Columns = None,
    time_format: TimeFormat = None,
    label: Label = BarLabel.OPEN,
    calendar: Annotated[
        str, typer.Option(help="exchange_calendars name, e.g. XNYS or CMES.")
    ] = "XNYS",
    outlier_sigmas: Annotated[float, typer.Option(min=1.0)] = 10.0,
    report_dir: Annotated[Path, typer.Option(help="For quality.html and .json.")] = Path("reports"),
    fail_on: Annotated[FailOn, typer.Option()] = FailOn.ERROR,
) -> None:
    """Run quality checks and write an HTML and a JSON report."""
    config = QualityConfig(calendar=calendar, outlier_sigmas=outlier_sigmas)
    found: list[SeriesReport] = []
    if csv is not None:
        size = timeframe or Timeframe.DAY
        fmt = _csv_format(size, tz, column, time_format, label)
        bars = load_csv(csv, csv.stem, fmt)
        issues = check_bars(bars, size, config)
        found.append(SeriesReport.create("csv-file", size.value, csv.stem, bars, issues))
    else:
        store, state = BarStore(data), StateStore(data)
        wanted = {name.strip() for name in symbols.split(",")} if symbols else None
        for key in store.list_series():
            if (
                (dataset and key.dataset != dataset)
                or (timeframe and key.timeframe is not timeframe)
                or (wanted and key.symbol not in wanted)
            ):
                continue
            bars = store.read(key)
            intervals = state.load(key).intervals
            until = intervals[-1].end if intervals else None
            issues = check_bars(bars, key.timeframe, config, until)
            found.append(
                SeriesReport.create(key.dataset, key.timeframe.value, key.symbol, bars, issues)
            )
        if not found:
            raise MdpError("no stored series match")

    report = QualityReport(datetime.now(UTC), config, found)
    for item in found:
        typer.echo(
            f"{item.dataset}/{item.timeframe}/{item.symbol}: {item.rows} bars, {item.status}"
        )
        for issue in item.issues:
            first = f" (first {issue.samples[0]})" if issue.samples else ""
            typer.echo(f"  {issue.severity:<7} {issue.check}: {issue.count} {issue.message}{first}")
    json_path, html_path = report.write(report_dir)
    typer.echo(f"report: {html_path} {json_path}")
    bad = report.count(Severity.ERROR)
    if fail_on is FailOn.WARNING:
        bad += report.count(Severity.WARNING)
    if bad and fail_on is not FailOn.NEVER:
        raise typer.Exit(1)


@app.command()
@_report_errors
def query(
    data: DataDir = Path("data"),
    sql: Annotated[
        str | None, typer.Option(help="DuckDB SELECT over the view `bars`; replaces the filters.")
    ] = None,
    dataset: Annotated[str | None, typer.Option(help="Dataset name.")] = None,
    timeframe: Annotated[Timeframe, typer.Option()] = Timeframe.DAY,
    symbols: Annotated[str | None, typer.Option(help="Comma-separated; default all.")] = None,
    start: Start = None,
    end: End = None,
    out: Annotated[
        Path | None, typer.Option(help="Write Bars contract .parquet or .csv instead of printing.")
    ] = None,
    limit: Annotated[int, typer.Option(min=1, help="Rows to print.")] = 20,
) -> None:
    """Print a query result, or export it with --out (format: docs/schema.md)."""
    store = BarStore(data)
    if sql is not None:
        if dataset or symbols or start or end:
            raise typer.BadParameter("--sql cannot be combined with filters")
        table = run_sql(store, sql)
    elif dataset is None:
        raise typer.BadParameter("give --dataset or --sql")
    else:
        names = [name.strip() for name in (symbols or "").split(",") if name.strip()]
        table = select_bars(store, dataset, timeframe, names, start, end)
    if out is not None:
        typer.echo(f"{out}: {write_bars(table, out)} bars")
        return
    typer.echo(table.slice(0, limit).to_pandas().to_string(index=False))
    if table.num_rows > limit:
        typer.echo(f"... {table.num_rows} rows in total; use --limit or --out")


@app.command()
@_report_errors
def continuous(
    dataset: Annotated[str, typer.Option(help="Dataset with the daily contract bars.")],
    contracts: Annotated[Path, typer.Option(help="CSV with columns root,symbol,expiry.")],
    root: Annotated[str, typer.Option(help="Product root in the contracts file.")],
    data: DataDir = Path("data"),
    rule: Annotated[RollRule, typer.Option()] = RollRule.VOLUME,
    adjust: Annotated[Adjust, typer.Option()] = Adjust.DIFFERENCE,
    confirm_days: Annotated[int, typer.Option(help="rule=volume: sessions in a row.")] = 1,
    days_before_expiry: Annotated[int, typer.Option(help="rule=calendar: sessions.")] = 5,
    calendar: Annotated[str, typer.Option(help="exchange_calendars name.")] = "CMES",
) -> None:
    """Build a back-adjusted continuous series ROOT.CONT from stored contracts."""
    config = RollConfig(rule, adjust, confirm_days, days_before_expiry, calendar)
    store = BarStore(data)
    chain = read_contracts(contracts, root)
    bars = {
        item.symbol: store.read(SeriesKey(dataset, Timeframe.DAY, item.symbol)) for item in chain
    }
    key = SeriesKey(f"{dataset}-{rule.value}-{adjust.value}", Timeframe.DAY, f"{root}.CONT")
    result = build_continuous(key.symbol, chain, bars, config)
    try:
        with store.lock(key):
            store.replace(key, result.bars)
            rolls_path = data / "rolls" / key.dataset / f"{key.symbol}.json"
            rolls = [roll.to_dict() for roll in result.rolls]
            atomic_write_text(rolls_path, json.dumps(rolls, indent=2) + "\n")
    except Timeout as error:
        raise lock_error(key, error) from error
    typer.echo(f"{key}: {len(result.bars)} bars, {len(result.rolls)} rolls ({rolls_path})")
    for roll in result.rolls:
        typer.echo(
            f"  {roll.effective} {roll.old} -> {roll.new}: {roll.reason}, "
            f"adjustment {roll.adjustment:g}"
        )


@app.command()
@_report_errors
def demo(
    out: Annotated[Path, typer.Option(help="Output directory, recreated on every run.")] = Path(
        "demo_output"
    ),
) -> None:
    """Run the whole pipeline offline on invented data."""
    from mdp.demo import run_demo

    run_demo(out)


def _csv_format(
    timeframe: Timeframe,
    tz: ZoneInfo | None,
    column: list[str] | None,
    time_format: str | None,
    label: BarLabel,
) -> CsvFormat:
    if tz is None:
        raise typer.BadParameter("CSV input needs --tz, for example America/Chicago")
    mapping = {}
    for item in column or []:
        name, separator, header = item.partition("=")
        if not separator:
            raise typer.BadParameter(f"--column {item!r} is not FIELD=HEADER")
        mapping[name] = header
    return CsvFormat(tz, timeframe, mapping, time_format, label)
