from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from mdp.errors import CsvFormatError
from mdp.providers.csv_files import BarLabel, CsvFormat, CsvProvider, load_csv
from mdp.schema import Timeframe
from mdp.storage import SeriesKey, WriteResult
from mdp.update import update_series

from conftest import NOW, at

CHICAGO = ZoneInfo("America/Chicago")
DAILY = CsvFormat(CHICAGO, Timeframe.DAY)
MINUTE = CsvFormat(CHICAGO, Timeframe.MINUTE)
HEADER = "Date,Open,High,Low,Last,Volume\n"


@pytest.fixture
def write(tmp_path):
    folder = tmp_path / "exports"
    folder.mkdir()

    def _write(text, name="ZZH24"):
        path = folder / f"{name}.csv"
        path.write_text(text)
        return path

    return _write


def test_dates_become_exchange_midnight_in_utc_across_dst(write):
    path = write(HEADER + "2024-03-08,1,2,0.5,1.5,10\n2024-03-11,1,2,0.5,1.5,11\n")
    bars = load_csv(path, "ZZH24", DAILY)
    assert bars["ts"].tolist() == [at("2024-03-08 06:00"), at("2024-03-11 05:00")]
    assert bars["close"].tolist() == [1.5, 1.5]


def test_explicit_columns_time_format_and_close_label(write):
    path = write("when,o,h,l,c,settle,v\n03/08/2024 08:31,1,2,0.5,1.5,9,10\n")
    fmt = CsvFormat(
        CHICAGO,
        Timeframe.MINUTE,
        columns={"ts": "when", "close": "c"},
        time_format="%m/%d/%Y %H:%M",
        label=BarLabel.CLOSE,
    )
    bars = load_csv(path, "ZZH24", fmt)
    assert bars["ts"].tolist() == [at("2024-03-08 14:30")]
    assert bars["close"].tolist() == [1.5]


def test_utc_offsets_in_the_file_win_over_the_configured_zone(write):
    text = "ts,open,high,low,close,volume\n2024-03-08T14:30:00Z,1,2,0.5,1.5,10\n"
    assert load_csv(write(text), "ZZH24", MINUTE)["ts"].tolist() == [at("2024-03-08 14:30")]


@pytest.mark.parametrize("local", ["2024-03-10 02:30", "2024-11-03 01:30"])
def test_skipped_and_repeated_local_times_are_refused(write, local):
    with pytest.raises(CsvFormatError, match="cannot interpret timestamps"):
        load_csv(write(HEADER + f"{local},1,2,0.5,1.5,10\n"), "ZZH24", MINUTE)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (HEADER, "no rows"),
        (HEADER + "2024-01-02,1,2,0.5,n/a,10\n", "line 2: close"),
        (HEADER + "2024-01-02,1,2,0.5,1.5,1.5\n", "whole number"),
        (HEADER + "02.01.2024,1,2,0.5,1.5,1\n", "timestamps"),
        ("Date,Open,High,Low,Volume\n2024-01-02,1,2,3,4\n", "one column for 'close'"),
        ("Date,Open,High,Low,Last,Settle,Volume\n2024-01-02,1,2,1,1,1,4\n", "several candidates"),
    ],
)
def test_unclear_files_are_refused(write, text, message):
    with pytest.raises(CsvFormatError, match=message):
        load_csv(write(text), "ZZH24", DAILY)


def update(path, store, state, timeframe=Timeframe.DAY):
    provider = CsvProvider(path.parent, "zz", DAILY)
    assert provider.symbols() == ["ZZH24"]
    return update_series(
        provider, store, state, "ZZH24", timeframe, at("1900-01-01"), None, NOW
    ).rows


def test_reimport_is_idempotent_and_takes_corrections(write, store, state):
    row = "2024-01-0{},1,2,0.5,{},10\n"
    path = write(HEADER + row.format(2, 1.5) + row.format(3, 1.5))
    assert update(path, store, state) == WriteResult(inserted=2)
    assert update(path, store, state) == WriteResult(unchanged=2)
    path = write(HEADER + row.format(3, 1.75) + row.format(4, 1.5))
    assert update(path, store, state) == WriteResult(inserted=1, changed=1)
    stored = store.read(SeriesKey("zz", Timeframe.DAY, "ZZH24"))
    assert stored["close"].tolist() == [1.5, 1.75, 1.5]


def test_repeated_rows_collapse_but_conflicting_rows_are_refused(write, store, state, caplog):
    row = "2024-01-02,1,2,0.5,1.5,10\n"
    assert update(write(HEADER + row * 2), store, state) == WriteResult(inserted=1)
    assert "dropped 1 repeated rows" in caplog.text
    with pytest.raises(CsvFormatError, match="1 timestamps have different bars"):
        update(write(HEADER + row + row.replace("1.5", "1.6")), store, state)


def test_timeframe_must_match_the_files(write, store, state):
    path = write(HEADER + "2024-01-02,1,2,0.5,1.5,10\n")
    with pytest.raises(CsvFormatError, match="1Day bars, not 1Min"):
        update(path, store, state, Timeframe.MINUTE)


def test_committed_examples_match_their_generator(tmp_path):
    from pathlib import Path

    from mdp.examples import write_all

    write_all(tmp_path)
    committed = Path(__file__).parent.parent / "examples"
    generated = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*.csv"))
    assert generated == sorted(p.relative_to(committed) for p in committed.rglob("*.csv"))
    for path in generated:
        pd.testing.assert_frame_equal(
            pd.read_csv(tmp_path / path), pd.read_csv(committed / path), check_exact=True
        )
