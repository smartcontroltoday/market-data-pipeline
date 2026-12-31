from datetime import timedelta

import pandas as pd
import pytest
from hypothesis import given
from hypothesis import strategies as st

from mdp.errors import SchemaError
from mdp.intervals import Coverage, Interval
from mdp.schema import STORAGE_COLUMNS, check_dataset, check_symbol, normalize, utc

from conftest import at

BASE = at("2024-01-01")
pairs = st.lists(st.tuples(st.integers(0, 60), st.integers(0, 60)), max_size=8)


def hour(value: int):
    return BASE + timedelta(hours=value)


@given(pairs, st.integers(0, 60), st.integers(0, 60))
def test_missing_is_exactly_the_uncovered_part(spans, start, end):
    coverage = Coverage(Interval(hour(a), hour(b)) for a, b in spans)
    covered = {h for a, b in spans for h in range(a, b)}
    gaps = coverage.missing(hour(start), hour(end))
    missing = {h for h in range(61) if any(g.start <= hour(h) < g.end for g in gaps)}
    assert missing == set(range(start, end)) - covered
    for gap in gaps:
        coverage = coverage.add(*gap)
    assert coverage.missing(hour(start), hour(end)) == []


@given(pairs)
def test_intervals_are_disjoint_and_order_independent(spans):
    items = [Interval(hour(a), hour(b)) for a, b in spans]
    coverage = Coverage(items)
    assert coverage == Coverage(reversed(items))
    for left, right in zip(coverage.intervals, coverage.intervals[1:], strict=False):
        assert left.end < right.start


def test_normalize_adds_optional_columns_and_sorts(daily):
    shuffled = daily.drop(columns=["vwap", "trade_count"]).sample(frac=1, random_state=1)
    result = normalize(shuffled)
    assert list(result.columns) == STORAGE_COLUMNS
    pd.testing.assert_frame_equal(result, daily)


@pytest.mark.parametrize(
    ("column", "value", "message"),
    [
        ("open", None, "missing values"),
        ("close", float("inf"), "finite"),
        ("volume", 1.5, "whole number"),
    ],
)
def test_normalize_rejects_unrepresentable_values(daily, column, value, message):
    bad = daily.astype({column: "float64"})
    bad.loc[0, column] = value
    with pytest.raises(SchemaError, match=message):
        normalize(bad)


def test_naive_timestamps_are_rejected(daily):
    with pytest.raises(SchemaError, match="timezone"):
        normalize(daily.assign(ts=daily["ts"].dt.tz_localize(None)))
    with pytest.raises(SchemaError, match="timezone"):
        utc(BASE.replace(tzinfo=None))


@pytest.mark.parametrize("name", ["../X", "a", "BTC/USD", "", ".", "A=B"])
def test_symbols_that_are_unsafe_as_paths_are_rejected(name):
    with pytest.raises(SchemaError):
        check_symbol(name)


def test_dataset_names():
    assert check_dataset("alpaca-sip-raw") == "alpaca-sip-raw"
    with pytest.raises(SchemaError):
        check_dataset("../x")
