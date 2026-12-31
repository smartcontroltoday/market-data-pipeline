"""Resume logic with an in-process provider. Real process kills are in test_kill_and_resume.py."""

import tempfile
from datetime import timedelta
from pathlib import Path

import pandas as pd
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from mdp.errors import MdpError, ProviderError
from mdp.providers.base import Page
from mdp.providers.synthetic import SyntheticProvider
from mdp.schema import Timeframe
from mdp.storage import BarStore, SeriesKey, StateStore, WriteResult
from mdp.update import update_series

from conftest import NOW, at

DAY = Timeframe.DAY
KEY = SeriesKey("synthetic", DAY, "SYNA")


class Interrupted(Exception):
    pass


class Flaky(SyntheticProvider):
    """Serves `pages_left` pages, then fails while the next one is being read."""

    def __init__(self, pages_left=None, page_size=7):
        super().__init__(page_size)
        self.pages_left = pages_left
        self.requests = []

    def fetch(self, symbol, timeframe, start, end):
        self.requests.append((start, end))
        for page in super().fetch(symbol, timeframe, start, end):
            if self.pages_left is not None:
                if self.pages_left == 0:
                    raise Interrupted
                self.pages_left -= 1
            yield page


class Restating(Flaky):
    restates_history = True


def run(provider, store, state, start="2024-01-01", end="2024-03-01", **options):
    return update_series(
        provider, store, state, "SYNA", DAY, at(start), at(end) if end else None, NOW, **options
    )


@pytest.fixture
def expected(tmp_path_factory):
    root = tmp_path_factory.mktemp("reference")
    store = BarStore(root)
    run(SyntheticProvider(), store, StateStore(root))
    return store.read(KEY)


def test_second_update_requests_nothing_and_adds_nothing(store, state, expected):
    provider = Flaky()
    assert run(provider, store, state).rows == WriteResult(inserted=len(expected))
    assert run(provider, store, state).pages == 0
    assert len(provider.requests) == 1
    pd.testing.assert_frame_equal(store.read(KEY), expected)


def test_refresh_downloads_again_without_duplicates(store, state, expected):
    run(Flaky(), store, state)
    result = run(Flaky(), store, state, refresh=True)
    assert result.rows == WriteResult(unchanged=len(expected))
    pd.testing.assert_frame_equal(store.read(KEY), expected)


def test_only_missing_ranges_are_requested(store, state):
    provider = Flaky()
    run(provider, store, state, "2024-02-01", "2024-02-10")
    run(provider, store, state, "2024-01-01", "2024-03-01")
    assert provider.requests[1:] == [
        (at("2024-01-01"), at("2024-02-01")),
        (at("2024-02-10"), at("2024-03-01")),
    ]


def test_exception_mid_download_resumes_after_the_last_page(store, state, expected):
    with pytest.raises(Interrupted):
        run(Flaky(pages_left=2), store, state)
    pd.testing.assert_frame_equal(store.read(KEY), expected.iloc[:14])
    provider = Flaky()
    result = run(provider, store, state)
    assert provider.requests[0][0] == expected["ts"].iloc[13] + timedelta(microseconds=1)
    assert result.rows == WriteResult(inserted=len(expected) - 14)
    pd.testing.assert_frame_equal(store.read(KEY), expected)


def test_crash_between_data_and_checkpoint_repeats_the_page(store, state, expected, monkeypatch):
    real_save, calls = StateStore.save, []

    def crash_on_second(self, key, coverage):
        calls.append(coverage)
        if len(calls) == 2:
            raise Interrupted
        real_save(self, key, coverage)

    with monkeypatch.context() as patch:
        patch.setattr(StateStore, "save", crash_on_second)
        with pytest.raises(Interrupted):
            run(Flaky(), store, state)
    assert len(store.read(KEY)) == 14, "the second page was stored but not recorded"
    result = run(Flaky(), store, state)
    assert result.rows == WriteResult(inserted=len(expected) - 14, unchanged=7)
    pd.testing.assert_frame_equal(store.read(KEY), expected)


@settings(max_examples=25, deadline=None)
@given(crashes=st.lists(st.integers(0, 6), max_size=5), page_size=st.integers(1, 30))
def test_any_sequence_of_interruptions_gives_the_uninterrupted_result(crashes, page_size):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        store, state = BarStore(root), StateStore(root)
        for pages in crashes:
            try:
                run(Flaky(pages, page_size), store, state)
            except Interrupted:
                continue
        run(Flaky(None, page_size), store, state)
        reference = [
            page.bars
            for page in SyntheticProvider().fetch("SYNA", DAY, at("2024-01-01"), at("2024-03-01"))
        ]
        pd.testing.assert_frame_equal(store.read(KEY), pd.concat(reference, ignore_index=True))


def test_restating_source_is_read_in_full_from_the_first_stored_bar(store, state, expected):
    run(Restating(), store, state)
    provider = Restating()
    result = run(provider, store, state, "2024-02-01", "2024-03-01")
    assert provider.requests[0][0] == expected["ts"].iloc[0]
    assert result.rows == WriteResult(unchanged=len(expected))


def test_interrupted_restating_update_writes_nothing(store, state):
    with pytest.raises(Interrupted):
        run(Restating(pages_left=2), store, state)
    assert store.list_series() == []


def test_unfinished_day_is_not_downloaded(store, state):
    run(Flaky(), store, state, "2024-05-20", None)
    assert store.read(KEY)["ts"].iloc[-1] == at("2024-05-31 04:00")  # NOW is Monday 2024-06-03


def test_minute_bars_stop_before_the_publication_delay(store, state):
    update_series(
        SyntheticProvider(), store, state, "SYNA", Timeframe.MINUTE, at("2024-06-03"), None, NOW
    )
    stored = store.read(SeriesKey("synthetic", Timeframe.MINUTE, "SYNA"))
    assert stored["ts"].iloc[-1] == at("2024-06-03 14:44")


def test_concurrent_update_of_one_series_is_refused(store, state):
    with store.lock(KEY), pytest.raises(MdpError, match="another process"):
        run(Flaky(), store, state)


@pytest.mark.parametrize("problem", ["stops early", "unsorted", "overclaims"])
def test_provider_that_breaks_the_paging_contract_is_refused(store, state, daily, problem):
    class Broken(SyntheticProvider):
        def fetch(self, symbol, timeframe, start, end):
            january = daily[daily["ts"] >= start].reset_index(drop=True)
            if problem == "stops early":
                yield Page(january.iloc[:3], at("2024-01-10"))
            elif problem == "unsorted":
                yield Page(january.iloc[5:8], at("2024-01-20"))
                yield Page(january.iloc[:3], end)
            else:
                yield Page(january.iloc[:3], end + timedelta(days=1))

    with pytest.raises(ProviderError):
        run(Broken(), store, state)
