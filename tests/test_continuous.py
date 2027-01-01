from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from mdp.continuous import (
    Adjust,
    Contract,
    RollConfig,
    RollRule,
    build_continuous,
    read_contracts,
)
from mdp.errors import ContinuousError
from mdp.providers.csv_files import CsvFormat, load_csv
from mdp.schema import Timeframe, normalize

FUTURES = Path(__file__).parent.parent / "examples" / "futures"
CHICAGO = ZoneInfo("America/Chicago")
DAILY = CsvFormat(CHICAGO, Timeframe.DAY)
CONTRACTS = read_contracts(FUTURES / "contracts.csv", "ZZ")
BARS = {
    c.symbol: load_csv(FUTURES / "bars" / f"{c.symbol}.csv", c.symbol, DAILY) for c in CONTRACTS
}


def small(symbol, first_close, volumes, days=("02", "03", "04", "05", "08", "09")):
    """Bars for consecutive January 2024 sessions; volume None means no bar."""
    rows = []
    for index, (day, volume) in enumerate(zip(days, volumes, strict=False)):
        if volume is None:
            continue
        close = first_close + index
        ts = pd.Timestamp(f"2024-01-{day}", tz="America/Chicago")
        rows.append((ts, symbol, close - 0.5, close + 1, close - 1, close, volume))
    columns = ["ts", "symbol", "open", "high", "low", "close", "volume"]
    return normalize(pd.DataFrame(rows, columns=columns))


# Hand-computable case: closes are A = 100..105 and B = 110..115 on 2, 3, 4, 5, 8, 9 January.
A = Contract("A", date(2024, 1, 8))
B = Contract("B", date(2024, 4, 8))
A_BARS = small("A", 100, [90, 80, 40, 30, 20])
B_BARS = small("B", 110, [10, 20, 50, 60, 70, 80])


def build(config, bars=None, contracts=(A, B)):
    return build_continuous("ZZ.CONT", contracts, bars or {"A": A_BARS, "B": B_BARS}, config)


def test_volume_roll_takes_effect_in_the_next_session():
    result = build(RollConfig(RollRule.VOLUME, Adjust.DIFFERENCE))
    roll = result.rolls[0]
    # B first trades more on 4 January, so B is used from 5 January.
    assert (roll.anchor, roll.effective) == (date(2024, 1, 4), date(2024, 1, 5))
    assert (roll.old_close, roll.new_close, roll.adjustment) == (102, 112, 10)
    assert result.bars["close"].tolist() == [110, 111, 112, 113, 114, 115]
    assert result.bars["volume"].tolist() == [90, 80, 40, 60, 70, 80]


def test_unadjusted_and_ratio():
    raw = build(RollConfig(adjust=Adjust.NONE))
    assert raw.bars["close"].tolist() == [100, 101, 102, 113, 114, 115]
    ratio = build(RollConfig(adjust=Adjust.RATIO))
    assert ratio.bars["close"].iloc[2] == pytest.approx(112)
    assert ratio.bars["close"].iloc[0] == pytest.approx(100 * 112 / 102)
    assert ratio.bars["close"].iloc[3:].tolist() == [113, 114, 115]


def test_confirm_days_delays_the_roll():
    assert build(RollConfig(confirm_days=2)).rolls[0].effective == date(2024, 1, 8)


def test_interrupted_streak_starts_again():
    bars = {"A": A_BARS, "B": small("B", 110, [10, 90, 10, 60, 70, 80])}
    assert build(RollConfig(confirm_days=2), bars).rolls[0].effective == date(2024, 1, 9)


def test_roll_at_expiry_when_volume_never_moves():
    bars = {"A": A_BARS, "B": small("B", 110, [1, 1, 1, 1, 1, 1])}
    roll = build(RollConfig(), bars).rolls[0]
    assert (roll.effective, roll.reason) == (date(2024, 1, 9), "expiry")


@pytest.mark.parametrize(("days", "effective"), [(0, "08"), (1, "05"), (3, "03")])
def test_calendar_roll(days, effective):
    result = build(RollConfig(RollRule.CALENDAR, days_before_expiry=days))
    assert result.rolls[0].effective == date.fromisoformat(f"2024-01-{effective}")


def test_example_chain_rolls():
    volume = build_continuous("ZZ.CONT", CONTRACTS, BARS, RollConfig())
    assert [(r.old, r.new) for r in volume.rolls] == [("ZZH24", "ZZM24"), ("ZZM24", "ZZU24")]
    # The generator gives every contract a premium 40 above the previous one.
    assert [r.adjustment for r in volume.rolls] == [40, 40]
    calendar = build_continuous("ZZ.CONT", CONTRACTS, BARS, RollConfig(RollRule.CALENDAR))
    assert [r.effective for r in calendar.rolls] == [date(2024, 3, 8), date(2024, 6, 14)]
    assert [r.effective for r in volume.rolls] != [r.effective for r in calendar.rolls]


@settings(max_examples=25, deadline=None)
@given(
    cut=st.integers(30, 170),
    rule=st.sampled_from(RollRule),
    confirm=st.integers(1, 4),
    days=st.integers(0, 12),
)
def test_contract_choice_uses_no_future_data(cut, rule, confirm, days):
    """Hiding everything after a session must not change the bars selected up to it."""
    config = RollConfig(rule, Adjust.NONE, confirm, days)
    full = build_continuous("ZZ.CONT", CONTRACTS, BARS, config).bars
    limit = full["ts"].iloc[cut]
    known = {symbol: bars[bars["ts"] <= limit] for symbol, bars in BARS.items()}
    partial = build_continuous("ZZ.CONT", CONTRACTS, known, config).bars
    pd.testing.assert_frame_equal(partial, full.iloc[: cut + 1])


@settings(max_examples=25, deadline=None)
@given(rule=st.sampled_from(RollRule), confirm=st.integers(1, 4), days=st.integers(0, 12))
def test_difference_adjustment_preserves_daily_changes(rule, confirm, days):
    config = RollConfig(rule, Adjust.DIFFERENCE, confirm, days)
    result = build_continuous("ZZ.CONT", CONTRACTS, BARS, config)
    frame = result.bars.set_index(result.bars["ts"].dt.tz_convert(CHICAGO).dt.date)
    starts = [frame.index[0], *(r.effective for r in result.rolls)]
    ends = [*(r.effective for r in result.rolls), date(2100, 1, 1)]
    for contract, start, end in zip(CONTRACTS, starts, ends, strict=True):
        own = BARS[contract.symbol]
        own = own.set_index(own["ts"].dt.tz_convert(CHICAGO).dt.date)["close"].diff()
        for day in frame.index[(frame.index >= start) & (frame.index < end)][1:]:
            # At a roll this is the new contract's own change, not the jump between contracts.
            assert frame["close"].diff()[day] == pytest.approx(own[day])
    last = BARS["ZZU24"]["close"].iloc[-1]
    assert frame["close"].iloc[-1] == last


def test_errors():
    with pytest.raises(ContinuousError, match="no common session"):
        build(
            RollConfig(RollRule.CALENDAR, days_before_expiry=1),
            {"A": A_BARS, "B": small("B", 110, [None, None, None, 60, 70, 80])},
        )
    with pytest.raises(ContinuousError, match="no contract has any bars"):
        build(RollConfig(), {"C": A_BARS})
    with pytest.raises(ContinuousError, match="no bars for M in the middle"):
        build(RollConfig(), contracts=(A, Contract("M", date(2024, 2, 8)), B))
    with pytest.raises(ContinuousError, match="same expiry"):
        build(RollConfig(), contracts=(A, Contract("B", A.expiry)))
    with pytest.raises(ContinuousError, match="reduce days_before_expiry"):
        build(RollConfig(RollRule.CALENDAR, days_before_expiry=20))
    with pytest.raises(ContinuousError, match="midnight"):
        shifted = A_BARS.assign(ts=A_BARS["ts"] + pd.Timedelta(hours=1))
        build(RollConfig(), {"A": shifted, "B": B_BARS})
    negative = A_BARS.assign(close=-1.0)
    with pytest.raises(ContinuousError, match="positive prices"):
        build(RollConfig(adjust=Adjust.RATIO), {"A": negative, "B": B_BARS})
    with pytest.raises(ContinuousError, match="lists no contracts"):
        read_contracts(FUTURES / "contracts.csv", "QQ")
