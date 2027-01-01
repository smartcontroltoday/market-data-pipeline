"""Quality checks on stored or exported bars. Checks report; they never change data."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum

import numpy as np
import numpy.typing as npt
import pandas as pd

from mdp.calendars import exchange_tz, schedule
from mdp.schema import PRICE_COLUMNS, Timeframe

type Mask = npt.NDArray[np.bool_]
type Minutes = npt.NDArray[np.int64]

MAX_SAMPLES = 5


class Severity(StrEnum):
    """ERROR: the data are wrong. WARNING: unusual, but a market can produce it."""

    ERROR = "error"
    WARNING = "warning"


CHECKS = {
    "duplicates": "More than one bar for the same symbol and time.",
    "ohlc": "High or low contradicts the other prices, or volume is negative.",
    "non_positive_price": "A price is zero or negative.",
    "missing_sessions": "The exchange calendar has a session, the data do not.",
    "missing_minutes": "Minutes of a regular session without a bar.",
    "timezone": "Timestamps look shifted against the exchange calendar.",
    "off_calendar": "Bars on days or at hours without trading.",
    "outliers": "A price move far outside the usual size for this series.",
}


@dataclass(frozen=True)
class QualityConfig:
    """Thresholds.

    An outlier is a log move larger than `outlier_sigmas` robust standard deviations (from the
    median absolute deviation, which the outliers themselves cannot inflate) and larger than
    `outlier_floor`, so that very quiet series do not produce noise.
    """

    calendar: str = "XNYS"
    outlier_sigmas: float = 10.0
    outlier_floor: float = 0.05
    outlier_min_bars: int = 20


@dataclass(frozen=True)
class Issue:
    """One finding: how many places and the first few of them."""

    check: str
    severity: Severity
    count: int
    message: str
    samples: list[str] = field(default_factory=list)


def check_bars(
    bars: pd.DataFrame,
    timeframe: Timeframe,
    config: QualityConfig,
    covered_until: datetime | None = None,
) -> list[Issue]:
    """Run every check on one series.

    `covered_until` extends the calendar check past the last bar, which finds a series that
    stopped although the download was recorded as complete.
    """
    if bars.empty:
        return []
    bars = bars.sort_values("ts", kind="stable", ignore_index=True)
    issues = [*_duplicates(bars), *_prices(bars), *_outliers(bars, config)]
    end = bars["ts"].iloc[-1] + timeframe.delta
    if covered_until is not None:
        end = max(end, pd.Timestamp(covered_until))
    check_time = _daily_calendar if timeframe is Timeframe.DAY else _minute_calendar
    issues += check_time(bars["ts"].drop_duplicates(ignore_index=True), end, config)
    order = list(CHECKS)
    return sorted(issues, key=lambda issue: order.index(issue.check))


def _duplicates(bars: pd.DataFrame) -> Iterable[Issue]:
    yield from _from_mask(
        bars, bars["ts"].duplicated(), "duplicates", Severity.ERROR, "surplus bars"
    )


def _prices(bars: pd.DataFrame) -> Iterable[Issue]:
    prices = bars[PRICE_COLUMNS]
    wrong = (
        (bars["high"] < prices.max(axis=1))
        | (bars["low"] > prices.min(axis=1))
        | (bars["volume"] < 0)
    )
    yield from _from_mask(bars, wrong, "ohlc", Severity.ERROR, "inconsistent bars")
    yield from _from_mask(
        bars,
        (prices <= 0).any(axis=1),
        "non_positive_price",
        Severity.WARNING,
        "bars; possible for some futures and for difference-adjusted history",
    )


def _outliers(bars: pd.DataFrame, config: QualityConfig) -> Iterable[Issue]:
    valid = (bars[PRICE_COLUMNS] > 0).all(axis=1)
    logs = pd.DataFrame(np.log(bars.loc[valid, PRICE_COLUMNS]))
    if len(logs) < config.outlier_min_bars:
        return
    change = logs["close"].diff()
    spread = float((change - change.median()).abs().median()) * 1.4826
    limit = max(config.outlier_sigmas * spread, config.outlier_floor)
    body = logs[["open", "close"]]
    found = (
        (change.abs() > limit)
        | (logs["high"] - body.max(axis=1) > limit)
        | (body.min(axis=1) - logs["low"] > limit)
    )
    yield from _from_mask(
        bars,
        found.reindex(bars.index, fill_value=False),
        "outliers",
        Severity.WARNING,
        f"bars with a move above {np.expm1(limit):.1%}; "
        "a bad print, a real event, or a split in unadjusted data",
    )


def _daily_calendar(
    ts: pd.Series[pd.Timestamp], end: datetime, config: QualityConfig
) -> list[Issue]:
    """Daily bars must carry the exchange-local midnight of a session."""
    issues: list[Issue] = []
    tz = exchange_tz(config.calendar)
    local = ts.dt.tz_convert(tz).dt.tz_localize(None)
    # The nearest midnight finds the intended day for stamps that are off by a timezone.
    days = (local + pd.Timedelta(hours=12)).dt.floor("D")
    shifted = local != days
    if shifted.any():
        hours = Counter(((local - days)[shifted] / pd.Timedelta(hours=1)).round(2))
        issues.append(
            Issue(
                "timezone",
                Severity.ERROR,
                int(shifted.sum()),
                f"bars are not at midnight {tz}; usual offset {hours.most_common(1)[0][0]:+g} h",
                _stamps(ts[shifted]),
            )
        )
    until = pd.Timestamp(end).tz_convert(tz).tz_localize(None) - pd.Timedelta(microseconds=1)
    sessions = pd.DatetimeIndex(schedule(config.calendar, days.iloc[0].date(), until.date()).index)
    extra = ~days.isin(sessions)
    if extra.any():
        names = [f"{day:%Y-%m-%d %a}" for day in days[extra].iloc[:MAX_SAMPLES]]
        issues.append(
            Issue(
                "off_calendar",
                Severity.ERROR,
                int(extra.sum()),
                f"bars on days without a {config.calendar} session",
                names,
            )
        )
    missing = ~sessions.isin(pd.DatetimeIndex(days))
    issues += _missing_sessions(sessions, missing)
    return issues


def _minute_calendar(
    ts: pd.Series[pd.Timestamp], end: datetime, config: QualityConfig
) -> list[Issue]:
    issues: list[Issue] = []
    tz = exchange_tz(config.calendar)
    have = _to_minutes(pd.DatetimeIndex(ts))
    first = (ts.iloc[0] - timedelta(days=1)).tz_convert(tz).date()
    last = (pd.Timestamp(end) + timedelta(days=1)).tz_convert(tz).date()
    table = schedule(config.calendar, first, last)
    opens = _to_minutes(pd.DatetimeIndex(table["open"]))
    closes = _to_minutes(pd.DatetimeIndex(table["close"]))

    shifts = _shifted_sessions(have, opens, closes)
    shift_of: dict[int, int] = {}
    if shifts is not None:
        hour = Counter(shifts.values()).most_common(1)[0][0]
        shift_of = shifts
        issues.append(
            Issue(
                "timezone",
                Severity.ERROR,
                len(shifts),
                f"sessions fit the {config.calendar} hours only when moved; "
                f"usual offset {hour:+d} h",
                [f"{table.index[i]:%Y-%m-%d} {h:+d} h" for i, h in shifts.items()][:MAX_SAMPLES],
            )
        )

    limit = _to_minutes(pd.DatetimeIndex([pd.Timestamp(end)]))[0]
    absent: Mask = np.zeros(len(opens), dtype=bool)
    ranges: list[tuple[int, int]] = []
    for i, (begin, close) in enumerate(zip(opens, closes, strict=True)):
        offset = shift_of.get(i, 0) * 60
        expected = np.arange(begin, close) + offset
        expected = expected[(expected >= have[0]) & (expected < limit)]
        if not len(expected):
            continue
        gaps = expected[~np.isin(expected, have)]
        if len(gaps) == len(expected):
            absent[i] = True
        elif len(gaps):
            splits = np.split(gaps, np.flatnonzero(np.diff(gaps) > 1) + 1)
            ranges += [(int(part[0]), len(part)) for part in splits]
    issues += _missing_sessions(pd.DatetimeIndex(table.index), absent)
    if ranges:
        issues.append(
            Issue(
                "missing_minutes",
                Severity.WARNING,
                sum(length for _, length in ranges),
                f"minutes in {len(ranges)} gaps; normal where nothing traded",
                [
                    f"{pd.Timestamp(start, unit='m'):%Y-%m-%dT%H:%MZ} +{length} min"
                    for start, length in ranges[:MAX_SAMPLES]
                ],
            )
        )
    if shifts is None:
        issues += _outside_hours(ts, have, opens, closes, config)
    return issues


def _shifted_sessions(have: Minutes, opens: Minutes, closes: Minutes) -> dict[int, int] | None:
    """Return {session index: hours} if whole-hour shifts explain the data better than none.

    Each session is tested on its own, because a wrong zone gives different offsets in summer and
    winter. One odd session is not evidence, so a third of the sessions must agree.

    Extended-hours bars can imitate a shift at the edges of the data, where part of the real
    session is out of range. A session the data do not reach is skipped, and a session they only
    partly reach counts if the shifted hours also account for most of the bars around it.
    """
    shifts: dict[int, int] = {}
    with_bars = 0
    for i, (begin, close) in enumerate(zip(opens, closes, strict=True)):
        if close <= have[0] or begin > have[-1]:
            continue
        expected = np.arange(begin, close)
        low, high = np.searchsorted(have, [begin - 14 * 60, close + 14 * 60])
        nearby = have[low:high]
        if not len(nearby):
            continue
        with_bars += 1
        share = {h: float(np.isin(expected + h * 60, nearby).mean()) for h in range(-14, 15)}
        best = max(share, key=lambda h: (share[h], -abs(h)))
        if share[best] < 0.5 or share[best] <= share[0] + 0.03:
            continue
        partial = begin < have[0] or close > have[-1] + 1
        if partial and np.isin(nearby, expected + best * 60).mean() < 0.7:
            continue
        shifts[i] = best
    return shifts if shifts and len(shifts) * 3 >= with_bars else None


def _outside_hours(
    ts: pd.Series[pd.Timestamp],
    have: Minutes,
    opens: Minutes,
    closes: Minutes,
    config: QualityConfig,
) -> Iterable[Issue]:
    """Allow six hours before the open and five after the close for extended trading."""
    session = np.searchsorted(opens - 6 * 60, have, side="right") - 1
    outside = (session < 0) | (have >= closes[session] + 5 * 60)
    if outside.any():
        yield Issue(
            "off_calendar",
            Severity.WARNING,
            int(outside.sum()),
            f"bars far from any {config.calendar} session: overnight trading or an error",
            _stamps(ts[outside]),
        )


def _missing_sessions(sessions: pd.DatetimeIndex, missing: Mask) -> Iterable[Issue]:
    if missing.any():
        yield Issue(
            "missing_sessions",
            Severity.ERROR,
            int(missing.sum()),
            "sessions without any bar",
            [f"{day:%Y-%m-%d}" for day in sessions[missing][:MAX_SAMPLES]],
        )


def _from_mask(
    bars: pd.DataFrame, mask: pd.Series[bool], check: str, severity: Severity, message: str
) -> Iterable[Issue]:
    if mask.any():
        yield Issue(check, severity, int(mask.sum()), message, _stamps(bars.loc[mask, "ts"]))


def _stamps(ts: pd.Series[pd.Timestamp]) -> list[str]:
    return [f"{value:%Y-%m-%dT%H:%MZ}" for value in ts.iloc[:MAX_SAMPLES]]


def _to_minutes(index: pd.DatetimeIndex) -> Minutes:
    """Whole minutes since 1970 in UTC."""
    return index.tz_convert("UTC").tz_localize(None).to_numpy("datetime64[m]").astype(np.int64)
