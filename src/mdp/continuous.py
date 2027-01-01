"""Continuous futures series from daily bars of individual contracts.

A roll is decided with data known at the close of a session and takes effect in the next session,
so the choice of contract contains no look-ahead. The price adjustment is different by nature:
back-adjusted prices change every time a new roll is added, and absolute levels far in the past
are not prices that traded.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from enum import StrEnum
from pathlib import Path

import pandas as pd

from mdp.calendars import exchange_tz, schedule
from mdp.errors import ContinuousError
from mdp.schema import PRICE_COLUMNS, check_symbol, normalize


class RollRule(StrEnum):
    """When to move to the next contract."""

    VOLUME = "volume"
    CALENDAR = "calendar"


class Adjust(StrEnum):
    """How to remove the price jump between contracts."""

    DIFFERENCE = "difference"
    RATIO = "ratio"
    NONE = "none"


@dataclass(frozen=True)
class Contract:
    """One listed contract and its last trading day."""

    symbol: str
    expiry: date


@dataclass(frozen=True)
class RollConfig:
    """Roll and adjustment settings.

    rule=volume: roll after the next contract traded more than the current one on `confirm_days`
    consecutive sessions. If that never happens, roll after the expiry session.
    rule=calendar: the next contract becomes active `days_before_expiry` sessions before expiry.
    """

    rule: RollRule = RollRule.VOLUME
    adjust: Adjust = Adjust.DIFFERENCE
    confirm_days: int = 1
    days_before_expiry: int = 5
    calendar: str = "CMES"

    def __post_init__(self) -> None:
        if self.confirm_days < 1:
            raise ContinuousError("confirm_days must be at least 1")
        if self.days_before_expiry < 0:
            raise ContinuousError("days_before_expiry must not be negative")


@dataclass(frozen=True)
class Roll:
    """One change of contract.

    `adjustment` is new minus old close (difference) or new over old close (ratio), measured on
    `anchor`: the last session before the roll in which both contracts have a bar.
    """

    effective: date
    old: str
    new: str
    reason: str
    anchor: date
    old_close: float
    new_close: float
    adjustment: float

    def to_dict(self) -> dict[str, object]:
        return {k: v.isoformat() if isinstance(v, date) else v for k, v in asdict(self).items()}


@dataclass(frozen=True)
class ContinuousSeries:
    """The joined bars and the rolls that produced them."""

    bars: pd.DataFrame
    rolls: list[Roll]


def read_contracts(path: Path, root: str) -> list[Contract]:
    """Read `root,symbol,expiry` rows. Expiry dates are input because exchanges set them."""
    try:
        table = pd.read_csv(path, dtype=str)
        rows = table.loc[table["root"] == root]
        found = [
            Contract(check_symbol(symbol), date.fromisoformat(expiry))
            for symbol, expiry in zip(rows["symbol"], rows["expiry"], strict=True)
        ]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise ContinuousError(f"cannot read contracts from {path}: {error}") from error
    if not found:
        raise ContinuousError(f"{path} lists no contracts for root {root!r}")
    return found


def build_continuous(
    symbol: str,
    contracts: Sequence[Contract],
    bars: Mapping[str, pd.DataFrame],
    config: RollConfig,
) -> ContinuousSeries:
    """Join daily contract bars into one series named `symbol`."""
    chain = sorted(contracts, key=lambda item: item.expiry)
    if len({item.expiry for item in chain}) != len(chain):
        raise ContinuousError("two contracts have the same expiry")
    tz = exchange_tz(config.calendar)
    frames = {c.symbol: _by_session(c.symbol, bars, tz) for c in chain}
    with_bars = [i for i, c in enumerate(chain) if not frames[c.symbol].empty]
    if not with_bars:
        raise ContinuousError("no contract has any bars")
    chain = chain[with_bars[0] : with_bars[-1] + 1]
    absent = [c.symbol for c in chain if frames[c.symbol].empty]
    if absent:
        raise ContinuousError(f"no bars for {', '.join(absent)} in the middle of the chain")

    segments: list[pd.DataFrame] = []
    rolls: list[Roll] = []
    begin = min(frames[chain[0].symbol].index)
    for current, following in zip(chain, [*chain[1:], None], strict=True):
        old = frames[current.symbol]
        if following is None:
            segments.append(old[(old.index >= begin) & (old.index <= current.expiry)])
            break
        new = frames[following.symbol]
        decision = _roll_session(current, old, new, begin, config)
        if decision is None:
            segments.append(old[old.index >= begin])
            break
        effective = decision[0]
        segments.append(old[(old.index >= begin) & (old.index < effective)])
        rolls.append(_make_roll(current.symbol, following.symbol, old, new, decision, config))
        begin = effective

    adjusted = _back_adjust(segments, rolls, config.adjust)
    result = pd.concat(adjusted).assign(symbol=symbol, trade_count=None, vwap=None)
    return ContinuousSeries(normalize(result.reset_index(drop=True)), rolls)


def _by_session(symbol: str, bars: Mapping[str, pd.DataFrame], tz: object) -> pd.DataFrame:
    frame = bars.get(symbol)
    if frame is None or frame.empty:
        return pd.DataFrame()
    local = frame["ts"].dt.tz_convert(str(tz))
    if (local != local.dt.normalize()).any():
        raise ContinuousError(f"{symbol}: expected daily bars stamped with midnight in {tz}")
    if local.duplicated().any():
        raise ContinuousError(f"{symbol}: duplicate sessions")
    return frame.set_index(pd.Index(local.dt.date, name="session")).sort_index()


def _by_day(frame: pd.DataFrame, column: str) -> dict[date, float]:
    return {day: float(value) for day, value in zip(frame.index, frame[column], strict=True)}


def _roll_session(
    current: Contract, old: pd.DataFrame, new: pd.DataFrame, begin: date, config: RollConfig
) -> tuple[date, str] | None:
    """Return the first session of the next contract, or None if the data end before a roll."""
    last_known: date = max(old.index.max(), new.index.max())
    margin = timedelta(days=2 * config.days_before_expiry + 30)
    first, last = min(begin, current.expiry) - margin, max(last_known, current.expiry) + margin
    sessions = [day.date() for day in schedule(config.calendar, first, last).index]

    if config.rule is RollRule.CALENDAR:
        until_expiry = [day for day in sessions if day <= current.expiry]
        effective = until_expiry[-1 - config.days_before_expiry]
        if effective <= begin:
            raise ContinuousError(
                f"{current.symbol} would be rolled out on {effective}, not after it becomes active "
                f"on {begin}; reduce days_before_expiry or remove the contract from the list"
            )
        reason = f"{config.days_before_expiry} sessions before expiry"
        return (effective, reason) if effective <= last_known else None

    old_volume, new_volume = _by_day(old, "volume"), _by_day(new, "volume")
    streak = 0
    for day in sorted(old_volume.keys() & new_volume.keys()):
        if not begin <= day < current.expiry:
            continue
        streak = streak + 1 if new_volume[day] > old_volume[day] else 0
        if streak == config.confirm_days:
            effective = next(item for item in sessions if item > day)
            reason = f"volume higher for {config.confirm_days} session(s)"
            return (effective, reason) if effective <= last_known else None
    effective = next(day for day in sessions if day > current.expiry)
    return (effective, "expiry") if effective <= last_known else None


def _make_roll(
    old_symbol: str,
    new_symbol: str,
    old: pd.DataFrame,
    new: pd.DataFrame,
    decision: tuple[date, str],
    config: RollConfig,
) -> Roll:
    effective, reason = decision
    old_closes, new_closes = _by_day(old, "close"), _by_day(new, "close")
    shared = [day for day in old_closes.keys() & new_closes.keys() if day < effective]
    if not shared:
        raise ContinuousError(
            f"{old_symbol} and {new_symbol} have no common session before {effective}, "
            "so the price difference at the roll is unknown"
        )
    anchor = max(shared)
    old_close, new_close = old_closes[anchor], new_closes[anchor]
    adjustment = 0.0
    if config.adjust is Adjust.DIFFERENCE:
        adjustment = round(new_close - old_close, 10)
    elif config.adjust is Adjust.RATIO:
        if old_close <= 0 or new_close <= 0:
            raise ContinuousError("ratio adjustment needs positive prices; use difference")
        adjustment = new_close / old_close
    return Roll(effective, old_symbol, new_symbol, reason, anchor, old_close, new_close, adjustment)


def _back_adjust(
    segments: list[pd.DataFrame], rolls: list[Roll], adjust: Adjust
) -> list[pd.DataFrame]:
    """Leave the newest segment unchanged and shift or scale the older ones onto it."""
    if adjust is Adjust.NONE:
        return segments
    result = [segments[-1]]
    total = 0.0 if adjust is Adjust.DIFFERENCE else 1.0
    for segment, roll in zip(reversed(segments[:-1]), reversed(rolls), strict=True):
        prices = segment[PRICE_COLUMNS]
        if adjust is Adjust.DIFFERENCE:
            total += roll.adjustment
            prices = (prices + total).round(10)
        else:
            total *= roll.adjustment
            prices = prices * total
        result.append(segment.assign(**{name: prices[name] for name in PRICE_COLUMNS}))
    return result[::-1]
