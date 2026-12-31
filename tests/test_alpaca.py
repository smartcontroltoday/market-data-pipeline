"""Alpaca adapter against hand-written synthetic responses (see fixtures/alpaca/README.md)."""

import json
import logging
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from mdp.errors import ProviderError
from mdp.providers.alpaca import AlpacaProvider, Credentials, parse_bars
from mdp.providers.http import PacedClient
from mdp.schema import Timeframe
from mdp.storage import SeriesKey, WriteResult
from mdp.update import update_series

from conftest import NOW, at

FIXTURES = Path(__file__).parent / "fixtures" / "alpaca"
KEYS = Credentials("test-key", "test-secret")
START, END = at("2024-01-01"), at("2024-01-09")


def fixture(name):
    return json.loads((FIXTURES / f"synthetic_{name}.json").read_text())


class Script:
    """Answers requests from a list of responses or exceptions and records what was asked."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json=answer)


class Clock:
    def __init__(self):
        self.time = 1000.0
        self.sleeps = []

    def now(self):
        return self.time

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.time += seconds


def paced(script, clock, rate=60_000, attempts=4):
    client = httpx.Client(base_url="https://test.invalid", transport=httpx.MockTransport(script))
    return PacedClient(client, rate, attempts, 1.0, clock.sleep, clock.now, clock.now)


def provider(script, clock=None, **options):
    return AlpacaProvider(KEYS, http=paced(script, clock or Clock()), **options)


def pages(script, timeframe=Timeframe.DAY, **options):
    return list(provider(script, **options).fetch("TESTA", timeframe, START, END))


def test_paging_and_field_mapping():
    script = Script(*(fixture(f"daily_page{n}") for n in (1, 2, 3)))
    result = pages(script)
    assert [len(page.bars) for page in result] == [2, 2, 1]
    assert result[0].covered_until == at("2024-01-03 05:00") + timedelta(microseconds=1)
    assert result[-1].covered_until == END
    row = result[0].bars.iloc[0]
    assert row["ts"] == at("2024-01-02 05:00")
    assert row[["open", "high", "low", "close"]].tolist() == [50.0, 51.2, 49.8, 51.0]
    assert (row["volume"], row["trade_count"], row["vwap"]) == (120000, 900, 50.61)
    sent = [dict(request.url.params) for request in script.requests]
    assert sent[0] == {
        "symbols": "TESTA",
        "timeframe": "1Day",
        "start": "2024-01-01T00:00:00Z",
        "end": "2024-01-08T23:59:59.999999Z",
        "limit": "10000",
        "adjustment": "raw",
        "feed": "sip",
        "sort": "asc",
    }
    assert sent[1] == {**sent[0], "page_token": "synthetic-token-1"}
    assert sent[2]["page_token"] == "synthetic-token-2"


def test_keys_go_into_headers_of_the_market_data_host_only():
    script = Script(fixture("empty"))
    api = AlpacaProvider(KEYS, transport=httpx.MockTransport(script))
    list(api.fetch("TESTA", Timeframe.DAY, START, END))
    request = script.requests[0]
    assert request.url.host == "data.alpaca.markets"
    assert request.url.path == "/v2/stocks/bars"
    assert request.headers["APCA-API-KEY-ID"] == "test-key"
    assert request.headers["APCA-API-SECRET-KEY"] == "test-secret"
    assert "test-" not in str(request.url)
    assert "test-" not in repr(KEYS)


def test_minute_response():
    result = pages(Script(fixture("minute")), Timeframe.MINUTE)
    assert result[0].bars["ts"].tolist() == [at("2024-07-01 13:30"), at("2024-07-01 13:32")]


def test_empty_response_and_empty_page_with_token():
    empty_with_token = {"bars": None, "currency": "USD", "next_page_token": "x"}
    result = pages(Script(empty_with_token, fixture("empty")))
    assert [page.covered_until for page in result] == [START, END]


def test_failure_on_second_page_then_resume(store, state):
    broken = httpx.Response(400, json={"message": "invalid page_token"})
    first = provider(Script(fixture("daily_page1"), broken))
    key = SeriesKey("alpaca-sip-raw", Timeframe.DAY, "TESTA")
    arguments = (store, state, "TESTA", Timeframe.DAY, START, END, NOW)
    with pytest.raises(ProviderError, match="invalid page_token"):
        update_series(first, *arguments)
    assert len(store.read(key)) == 2

    script = Script(fixture("daily_page2"), fixture("daily_page3"))
    assert update_series(provider(script), *arguments).rows == WriteResult(inserted=3)
    assert script.requests[0].url.params["start"] == "2024-01-03T05:00:00.000001Z"
    assert len(store.read(key)) == 5


def test_retries_transient_failures_with_growing_delays():
    clock = Clock()
    script = Script(
        httpx.Response(500, json={"message": "internal"}),
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("slow"),
        fixture("empty"),
    )
    paced(script, clock).get_json("/x", {})
    waits = [seconds for seconds in clock.sleeps if seconds > 0.1]
    assert len(waits) == 3
    for exponent, wait in enumerate(waits):
        assert 0.5 * 2**exponent <= wait <= 2**exponent


def test_rate_limit_waits_until_the_announced_reset():
    clock = Clock()
    limited = httpx.Response(429, headers={"X-RateLimit-Reset": "1042"}, json={"message": "slow"})
    paced(Script(limited, fixture("empty")), clock).get_json("/x", {})
    assert clock.time >= 1042


def test_gives_up_after_the_last_attempt():
    script = Script(*(httpx.Response(503, text="down") for _ in range(4)))
    with pytest.raises(ProviderError, match="gave up after 4 attempts: HTTP 503: down"):
        paced(script, Clock()).get_json("/x", {})
    assert len(script.requests) == 4


def test_permanent_errors_are_not_retried(caplog):
    caplog.set_level(logging.DEBUG)
    script = Script(httpx.Response(403, json=fixture("error_403")))
    with pytest.raises(ProviderError, match="does not permit querying recent SIP"):
        pages(script)
    assert len(script.requests) == 1
    assert "test-secret" not in caplog.text


def test_requests_are_spaced_evenly():
    clock = Clock()
    http = paced(Script(*({"n": n} for n in range(5))), clock, rate=120)
    for _ in range(5):
        http.get_json("/x", {})
    assert clock.sleeps == [0.5] * 4


@pytest.mark.parametrize(
    "body",
    [
        {"message": "?"},
        {"bars": {"OTHER": []}, "next_page_token": None},
        {"bars": {"TESTA": [{"t": "2024-01-02T05:00:00Z", "o": 1}]}, "next_page_token": None},
        {"bars": {"TESTA": [{"t": "yesterday"}]}, "next_page_token": None},
    ],
)
def test_unexpected_bodies_are_errors(body):
    with pytest.raises(ProviderError):
        parse_bars(body, "TESTA")


def test_repeated_page_token_is_an_error():
    page = {"bars": {}, "next_page_token": "same"}
    with pytest.raises(ProviderError, match="same page token"):
        pages(Script(page, page))


def test_dataset_separates_feeds_and_adjustments():
    assert provider(None).dataset == "alpaca-sip-raw"
    adjusted = provider(None, feed="iex", adjustment="split")
    assert adjusted.dataset == "alpaca-iex-split"
    assert adjusted.restates_history
    assert not provider(None).restates_history
    with pytest.raises(ProviderError, match="unknown feed"):
        provider(None, feed="x")
    with pytest.raises(ProviderError, match="unknown adjustment"):
        provider(None, adjustment="x")


def test_credentials_from_file_and_environment(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    with pytest.raises(ProviderError, match=r"\.env\.example"):
        Credentials.load(env)
    env.write_text("APCA_API_KEY_ID=file-key\nAPCA_API_SECRET_KEY=file-secret\n")
    assert Credentials.load(env) == Credentials("file-key", "file-secret")
    monkeypatch.setenv("APCA_API_KEY_ID", "env-key")
    assert Credentials.load(env) == Credentials("env-key", "file-secret")
