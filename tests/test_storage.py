import tempfile
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from mdp.errors import SchemaError, StateError
from mdp.intervals import Coverage
from mdp.schema import STORAGE_SCHEMA, Timeframe
from mdp.storage import BarStore, SeriesKey, WriteResult

from conftest import at

KEY = SeriesKey("test", Timeframe.DAY, "SYNA")


def test_round_trip_and_year_partitions(store, daily):
    assert store.upsert(KEY, daily) == WriteResult(inserted=len(daily))
    pd.testing.assert_frame_equal(store.read(KEY), daily)
    paths = store.partitions(KEY)
    assert [p.parent.name for p in paths] == ["year=2023", "year=2024"]
    assert pq.read_schema(paths[0]).equals(STORAGE_SCHEMA)
    assert store.list_series() == [KEY]
    assert store.first_ts(KEY) == daily["ts"].iloc[0]


def test_repeated_upsert_changes_nothing(store, daily):
    store.upsert(KEY, daily)
    before = [p.stat().st_mtime_ns for p in store.partitions(KEY)]
    assert store.upsert(KEY, daily) == WriteResult(unchanged=len(daily))
    assert [p.stat().st_mtime_ns for p in store.partitions(KEY)] == before


def test_corrected_bar_replaces_the_stored_one(store, daily):
    store.upsert(KEY, daily)
    fixed = daily.iloc[[3]].assign(close=1.25)
    assert store.upsert(KEY, fixed) == WriteResult(changed=1)
    result = store.read(KEY)
    assert len(result) == len(daily)
    assert result["close"].iloc[3] == 1.25


@settings(max_examples=30, deadline=None)
@given(st.lists(st.tuples(st.integers(0, 80), st.integers(0, 80)), min_size=1, max_size=5))
def test_any_overlapping_writes_store_each_bar_once(daily, spans):
    with tempfile.TemporaryDirectory() as folder:
        store = BarStore(Path(folder))
        wanted = set()
        for a, b in spans:
            store.upsert(KEY, daily.iloc[a:b])
            wanted |= set(range(a, min(b, len(daily))))
        expected = daily.iloc[sorted(wanted)].reset_index(drop=True)
        pd.testing.assert_frame_equal(store.read(KEY), expected)


def test_wrong_symbol_and_duplicates_are_refused(store, daily):
    with pytest.raises(SchemaError, match="cannot be written"):
        store.upsert(SeriesKey("test", Timeframe.DAY, "OTHER"), daily)
    with pytest.raises(SchemaError, match="duplicate"):
        store.upsert(KEY, pd.concat([daily, daily.iloc[[0]]]))


def test_failed_write_keeps_the_old_file(store, daily, monkeypatch):
    store.upsert(KEY, daily)

    def broken(table, where, **_):
        Path(where).write_bytes(b"half a file")
        raise OSError("disk full")

    monkeypatch.setattr("mdp.storage.pq.write_table", broken)
    with pytest.raises(OSError, match="disk full"):
        store.upsert(KEY, daily.assign(close=1.0))
    pd.testing.assert_frame_equal(store.read(KEY), daily)
    assert [p.name for p in store.partitions(KEY)[0].parent.iterdir()] == ["bars.parquet"]


def test_replace_removes_old_partitions(store, daily):
    store.upsert(KEY, daily)
    recent = daily[daily["ts"].dt.year == 2024].reset_index(drop=True)
    store.replace(KEY, recent)
    pd.testing.assert_frame_equal(store.read(KEY), recent)


def test_state_round_trip_and_corruption(state):
    coverage = Coverage().add(at("2024-01-01"), at("2024-02-01"))
    assert state.load(KEY) == Coverage()
    state.save(KEY, coverage)
    assert state.load(KEY) == coverage
    state.path(KEY).write_text("{")
    with pytest.raises(StateError, match="Deleting it is safe"):
        state.load(KEY)
