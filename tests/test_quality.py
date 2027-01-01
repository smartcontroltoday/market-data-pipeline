"""Every check has a fixture that triggers it, and only it, on otherwise clean bars."""

import json
from datetime import date

import pandas as pd
import pytest

from mdp import synthetic
from mdp.quality import CHECKS, Issue, QualityConfig, Severity, check_bars
from mdp.report import QualityReport, SeriesReport
from mdp.schema import Timeframe

from conftest import NOW, at

DAY, MINUTE = Timeframe.DAY, Timeframe.MINUTE
CONFIG = QualityConfig()


@pytest.fixture(scope="module")
def minutes():
    # The US clock change on 2024-03-10 is inside this range.
    return synthetic.minute_bars("SYNA", date(2024, 3, 7), date(2024, 3, 13))


def find(bars, timeframe=DAY, config=CONFIG, until=None):
    return {issue.check: issue for issue in check_bars(bars, timeframe, config, until)}


def duplicated(bars):
    return pd.concat([bars, bars.iloc[[5, 5]]])


def high_below_low(bars):
    bars.loc[3, ["high", "low"]] = bars.loc[3, ["low", "high"]].to_numpy()
    return bars


def negative_price(bars):
    bars[["open", "high", "low", "close"]] -= bars["low"].min() + 1
    return bars


def sessions_removed(bars):
    return bars.drop(index=[10, 11, 20])


def midnight_utc(bars):
    local = bars["ts"].dt.tz_convert("America/New_York")
    return bars.assign(ts=local.dt.tz_localize(None).dt.tz_localize("UTC"))


def weekend_bar(bars):
    saturday = bars.iloc[[7]].assign(ts=pd.Timestamp("2024-01-06", tz="America/New_York"))
    return pd.concat([bars, saturday.assign(ts=saturday["ts"].dt.tz_convert("UTC"))])


def tenfold_price(bars):
    bars.loc[30, ["open", "high", "low", "close"]] *= 10
    return bars


def minutes_removed(bars):
    return bars.drop(index=[100, 101, 102, 700])


DAILY_FIXTURES = {
    "duplicates": (duplicated, Severity.ERROR, 2),
    "ohlc": (high_below_low, Severity.ERROR, 1),
    "non_positive_price": (negative_price, Severity.WARNING, None),
    "missing_sessions": (sessions_removed, Severity.ERROR, 3),
    "timezone": (midnight_utc, Severity.ERROR, 82),
    "off_calendar": (weekend_bar, Severity.ERROR, 1),
    "outliers": (tenfold_price, Severity.WARNING, 2),
}


def test_every_check_has_a_fixture():
    assert set(DAILY_FIXTURES) | {"missing_minutes"} == set(CHECKS)


@pytest.mark.parametrize("check", DAILY_FIXTURES)
def test_daily_defect_triggers_exactly_its_check(daily, check):
    spoil, severity, count = DAILY_FIXTURES[check]
    found = find(spoil(daily.copy()))
    if check == "non_positive_price":
        found.pop("outliers", None)  # A shifted price level makes the remaining moves large.
    assert set(found) == {check}
    assert found[check].severity is severity
    assert found[check].count == (count or found[check].count)
    assert found[check].samples


def test_clean_bars_have_no_findings(daily, minutes):
    assert find(daily) == {}
    assert find(minutes, MINUTE) == {}
    assert find(daily.iloc[:0]) == {}


def test_missing_minutes(minutes):
    issue = find(minutes_removed(minutes), MINUTE)
    assert set(issue) == {"missing_minutes"}
    assert issue["missing_minutes"].count == 4
    assert issue["missing_minutes"].samples == [
        "2024-03-07T16:10Z +3 min",
        "2024-03-08T19:40Z +1 min",
    ]


def test_missing_session_in_minute_bars(minutes):
    kept = minutes[minutes["ts"].dt.date != date(2024, 3, 11)]
    assert find(kept, MINUTE)["missing_sessions"].samples == ["2024-03-11"]


def test_local_time_labelled_as_utc_is_found_across_the_clock_change(minutes):
    issue = find(midnight_utc(minutes), MINUTE)
    assert set(issue) == {"timezone"}, "the shift must not also be reported as gaps"
    assert issue["timezone"].count == 5
    assert issue["timezone"].samples[0] == "2024-03-07 -5 h"
    assert issue["timezone"].samples[-1] == "2024-03-13 -4 h"


def test_one_hour_shift_of_nearly_round_the_clock_futures():
    bars = synthetic.minute_bars("ZZ", date(2024, 1, 8), date(2024, 1, 11), "CMES")
    config = QualityConfig(calendar="CMES")
    assert find(bars, MINUTE, config) == {}
    moved = bars.assign(ts=bars["ts"] + pd.Timedelta(hours=1))
    assert "timezone" in find(moved, MINUTE, config)


def test_sparse_and_extended_hours_data_are_not_called_a_timezone_error(minutes):
    sparse = minutes.sample(frac=0.3, random_state=3)
    assert "timezone" not in find(sparse, MINUTE)
    evening = minutes.iloc[[389]].assign(ts=at("2024-03-07 23:30"))
    assert find(pd.concat([minutes, evening]), MINUTE) == {}


def test_minute_bars_on_a_weekend(minutes):
    sunday = minutes.iloc[[0]].assign(ts=at("2024-03-10 15:00"))
    issue = find(pd.concat([minutes, sunday]), MINUTE)
    assert set(issue) == {"off_calendar"}


def test_series_that_stopped_early_is_found_with_the_checkpoint(daily):
    assert find(daily, until=at("2024-03-01 05:00")) == {}
    issue = find(daily, until=at("2024-03-06 05:00"))["missing_sessions"]
    assert issue.samples == ["2024-03-01", "2024-03-04", "2024-03-05"]


def test_half_day_and_holiday_are_not_gaps():
    half = synthetic.minute_bars("SYNA", date(2024, 7, 2), date(2024, 7, 5))
    assert len(half) == 390 + 210 + 390
    assert find(half, MINUTE) == {}


def test_bad_wick_is_an_outlier(daily):
    bars = daily.copy()
    bars.loc[12, "low"] = bars.loc[12, "low"] / 2
    assert set(find(bars)) == {"outliers"}


def test_report_files(tmp_path, daily):
    issue = Issue("ohlc", Severity.ERROR, 1, "<b>x</b>", ["2024-01-02T05:00Z"])
    series = [
        SeriesReport.create("d", "1Day", "GOOD", daily, []),
        SeriesReport.create("d", "1Day", "BAD", daily, [issue]),
    ]
    json_path, html_path = QualityReport(NOW, CONFIG, series).write(tmp_path)
    content = json.loads(json_path.read_text())
    assert content["summary"] == {"ok": 1, "warning": 0, "error": 1}
    assert content["series"][1]["status"] == "error"
    assert content["series"][1]["issues"][0]["count"] == 1
    assert content["series"][0]["first_ts"] == "2023-11-01T04:00:00Z"
    html = html_path.read_text()
    assert "&lt;b&gt;x&lt;/b&gt;" in html
    assert "<b>x</b>" not in html
    assert all(check in html for check in CHECKS)


@pytest.mark.parametrize("hours", [16, 24, 72])
def test_extended_hours_from_midnight_utc_are_not_shifted(daily, hours):
    """Found by the live check: a UTC day of extended-hours bars begins after the last session.

    That earlier session has no bar at its own hours, and the night bars must not stand in for it.
    With 16 hours the data also end in the middle of a session.
    """
    ts = pd.date_range("2024-03-06", periods=hours * 60, freq="min", tz="UTC", unit="us")
    first = daily.iloc[[0]].drop(columns="ts")
    bars = first.loc[first.index.repeat(len(ts))].reset_index(drop=True).assign(ts=ts)
    found = find(bars, MINUTE)
    assert "timezone" not in found
    assert "missing_minutes" not in found
    assert "missing_sessions" not in found


def test_single_shifted_session_is_still_found(minutes):
    day = minutes[minutes["ts"].dt.date == date(2024, 3, 7)].reset_index(drop=True)
    assert set(find(midnight_utc(day), MINUTE)) == {"timezone"}
