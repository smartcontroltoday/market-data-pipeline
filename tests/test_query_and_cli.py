import json
from datetime import date

import pandas as pd
import pyarrow.parquet as pq
import pytest
from typer.testing import CliRunner

from mdp import synthetic
from mdp.cli import app
from mdp.errors import QueryError
from mdp.query import run_sql, select_bars, write_bars
from mdp.schema import CONTRACT_COLUMNS, CONTRACT_SCHEMA, Timeframe
from mdp.storage import BarStore, SeriesKey

from conftest import at

DAY = Timeframe.DAY
UPDATE = ["update", "--provider", "synthetic", "--symbols", "SYNA,SYNB"]
JANUARY = ["--start", "2024-01-01", "--end", "2024-02-01"]


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def _run(*args, code=0):
        result = CliRunner().invoke(app, [str(arg) for arg in args])
        assert result.exit_code == code, result.output
        return result.output

    return _run


def test_select_filters_and_contract_types(store, daily):
    store.upsert(SeriesKey("a", DAY, "SYNA"), daily)
    store.upsert(SeriesKey("a", DAY, "600519"), daily.assign(symbol="600519"))
    store.upsert(SeriesKey("b", DAY, "SYNA"), daily)
    table = select_bars(store, "a", DAY, ["600519"], at("2024-01-01"), at("2024-02-01"))
    assert table.column_names == CONTRACT_COLUMNS
    assert set(table["symbol"].to_pylist()) == {"600519"}
    assert table.num_rows == 21
    assert select_bars(store, "a", DAY).num_rows == 2 * len(daily)


def test_exports_follow_the_bars_contract(store, daily, tmp_path):
    store.upsert(SeriesKey("a", DAY, "SYNA"), daily)
    table = select_bars(store, "a", DAY)
    assert write_bars(table, tmp_path / "x.parquet") == len(daily)
    exported = pq.read_table(tmp_path / "x.parquet")
    assert exported.schema.equals(CONTRACT_SCHEMA)
    pd.testing.assert_frame_equal(exported.to_pandas(), daily[CONTRACT_COLUMNS])

    write_bars(table, tmp_path / "x.csv")
    lines = (tmp_path / "x.csv").read_text().splitlines()
    assert lines[0] == "ts,symbol,open,high,low,close,volume"
    assert lines[1].startswith("2023-11-01T04:00:00Z,SYNA,")
    restored = pd.read_csv(tmp_path / "x.csv", parse_dates=["ts"])
    assert restored["close"].tolist() == daily["close"].tolist()
    assert restored["ts"].tolist() == daily["ts"].tolist()


def test_sql_export_is_validated(store, daily, tmp_path):
    store.upsert(SeriesKey("a", DAY, "SYNA"), daily)
    store.upsert(SeriesKey("b", DAY, "SYNA"), daily)
    good = run_sql(store, "SELECT * FROM bars WHERE dataset = 'a' AND volume > 0")
    assert write_bars(good, tmp_path / "x.parquet") == len(daily)
    for sql, message in [
        ("SELECT * FROM bars", "several rows share"),
        ("SELECT ts, close FROM bars", "lacks symbol"),
        ("SELECT * FROM bars WHERE false", "no bars"),
        ("SELECT * REPLACE (NULL::DOUBLE AS close) FROM bars", "missing values"),
    ]:
        with pytest.raises(QueryError, match=message):
            write_bars(run_sql(store, sql), tmp_path / "y.parquet")
    with pytest.raises(QueryError, match=r"\.parquet or \.csv"):
        write_bars(good, tmp_path / "x.txt")
    with pytest.raises(QueryError):
        run_sql(store, "SELEC 1")
    assert not (tmp_path / "y.parquet").exists()


def test_cli_update_twice_has_no_duplicates(run):
    first = run(*UPDATE, *JANUARY)
    assert "synthetic/1Day/SYNA: 1 pages, 21 new, 0 changed, 0 unchanged" in first
    assert "SYNA: 0 pages, 0 new" in run(*UPDATE, *JANUARY)
    assert "SYNA: 1 pages, 0 new, 0 changed, 21 unchanged" in run(*UPDATE, *JANUARY, "--refresh")
    counts = "SELECT count(*) AS n, count(DISTINCT (symbol, ts)) AS d FROM bars"
    assert run("query", "--sql", counts).split() == ["n", "d", "42", "42"]


def test_cli_check_store_exit_codes(run, tmp_path):
    run(*UPDATE, *JANUARY)
    assert "synthetic/1Day/SYNB: 21 bars, ok" in run("check")
    store = BarStore(tmp_path / "data")
    key = SeriesKey("synthetic", DAY, "SYNA")
    store.replace(key, store.read(key).drop(index=[5]))
    output = run("check", code=1)
    assert "missing_sessions: 1" in output
    report = json.loads((tmp_path / "reports" / "quality.json").read_text())
    assert report["summary"] == {"ok": 1, "warning": 0, "error": 1}
    run("check", "--fail-on", "never")
    run("check", "--symbols", "SYNB")
    run("check", "--dataset", "other", code=2)


def test_cli_check_reads_stored_duplicates(run, tmp_path):
    """Duplicates cannot come from update, but a file changed by hand must not hide them."""
    run(*UPDATE, *JANUARY)
    path = BarStore(tmp_path / "data").partitions(SeriesKey("synthetic", DAY, "SYNA"))[0]
    table = pq.ParquetFile(path).read().to_pandas()
    pd.concat([table, table.iloc[[2]]]).to_parquet(path, index=False)
    assert "duplicates: 1" in run("check", code=1)
    run(*UPDATE, *JANUARY, "--refresh")
    run("check")


def test_cli_export(run, tmp_path):
    run(*UPDATE, *JANUARY)
    args = ["query", "--dataset", "synthetic", "--symbols", "SYNB", "--out", "out/b.parquet"]
    assert "21 bars" in run(*args)
    expected = synthetic.daily_bars("SYNB", date(2024, 1, 1), date(2024, 1, 31))[CONTRACT_COLUMNS]
    pd.testing.assert_frame_equal(pd.read_parquet(tmp_path / "out" / "b.parquet"), expected)
    assert "21 rows in total" in run("query", "--dataset", "synthetic", "--symbols", "SYNA")


def test_cli_usage_errors(run):
    assert "no bars stored" in run("query", "--dataset", "x", code=2)
    run("query", code=2)
    run("query", "--sql", "SELECT 1", "--dataset", "x", code=2)
    run("update", "--provider", "synthetic", "--symbols", "SYNA", code=2)
    run("update", "--provider", "synthetic", "--start", "2024-01-01", code=2)
    run("update", "--provider", "csv", code=2)
    run("update", "--provider", "csv", "--path", ".", code=2)
    run("update", "--provider", "csv", "--path", ".", "--tz", "Mars/Base", code=2)
    run("update", "--provider", "synthetic", "--symbols", "a/b", "--start", "2024-01-01", code=2)
    run("update", "--provider", "synthetic", "--symbols", "SYNA", "--start", "1.1.24", code=2)
    output = run(
        "update", "--provider", "alpaca", "--symbols", "A", "--start", "2024-01-01", code=2
    )
    assert "Alpaca keys not found" in output


def test_demo(run, tmp_path):
    output = run("demo")
    assert "124 unchanged" in output
    assert "ZZM24 -> ZZU24" in output
    for name in ("defects/quality.html", "defects/quality.json", "store/quality.html"):
        assert (tmp_path / "demo_output" / "reports" / name).is_file()
    defects = json.loads((tmp_path / "demo_output/reports/defects/quality.json").read_text())
    assert [issue["check"] for issue in defects["series"][0]["issues"]] == [
        "duplicates",
        "ohlc",
        "missing_sessions",
        "off_calendar",
        "outliers",
    ]
    exported = pq.read_table(tmp_path / "demo_output" / "bars.parquet")
    assert exported.schema.equals(CONTRACT_SCHEMA)
    run("demo")

    (tmp_path / "mine").mkdir()
    (tmp_path / "mine" / "file").touch()
    assert "not created by the demo" in run("demo", "--out", "mine", code=2)
    assert (tmp_path / "mine" / "file").exists()
