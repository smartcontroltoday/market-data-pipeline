"""SIGKILL a downloading process, start a new one, and compare with an uninterrupted download."""

import signal
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from mdp.schema import Timeframe
from mdp.storage import BarStore, SeriesKey, StateStore

from fake_alpaca import FakeAlpaca

KEY = SeriesKey("alpaca-sip-raw", Timeframe.DAY, "SYNA")
WORKER = Path(__file__).with_name("kill_worker.py")

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="needs SIGKILL")


def worker(root, url, *extra):
    return subprocess.Popen(
        [sys.executable, str(WORKER), str(root), url, *extra], stdout=subprocess.PIPE, text=True
    )


def finish(process):
    out, _ = process.communicate(timeout=60)
    assert process.returncode == 0
    return tuple(int(value) for value in out.split())


def prices(bars):
    return bars.drop(columns=["trade_count", "vwap"])


def test_process_killed_while_waiting_for_a_page(tmp_path, daily):
    with FakeAlpaca(daily, block_on_request=4) as api:
        process = worker(tmp_path, api.url)
        assert api.blocked.wait(60)
        process.send_signal(signal.SIGKILL)
        process.communicate(timeout=60)
        assert process.returncode == -signal.SIGKILL
    pd.testing.assert_frame_equal(prices(BarStore(tmp_path).read(KEY)), prices(daily.iloc[:30]))

    with FakeAlpaca(daily) as api:
        assert finish(worker(tmp_path, api.url)) == (len(daily) - 30, 0, 0)
        first = api.queries[0]
        assert "page_token" not in first
        assert datetime.fromisoformat(first["start"]) > daily["ts"].iloc[29]
        requests = len(api.queries)
        assert finish(worker(tmp_path, api.url)) == (0, 0, 0)
        assert len(api.queries) == requests, "a complete range must not be requested again"
    pd.testing.assert_frame_equal(prices(BarStore(tmp_path).read(KEY)), prices(daily))


def test_process_killed_between_data_and_checkpoint(tmp_path, daily):
    with FakeAlpaca(daily) as api:
        process = worker(tmp_path, api.url, "3")
        process.communicate(timeout=60)
        assert process.returncode == -signal.SIGKILL
        assert len(BarStore(tmp_path).read(KEY)) == 30
        covered = StateStore(tmp_path).load(KEY).intervals[-1].end
        assert daily["ts"].iloc[19] < covered < daily["ts"].iloc[20]

        assert finish(worker(tmp_path, api.url)) == (len(daily) - 30, 0, 10)
    pd.testing.assert_frame_equal(prices(BarStore(tmp_path).read(KEY)), prices(daily))
