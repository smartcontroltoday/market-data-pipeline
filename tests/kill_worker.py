"""Runs one update in its own process, so that the test can kill it.

Usage: kill_worker.py ROOT URL [SAVE_NUMBER]
With SAVE_NUMBER the process kills itself after the bars of that page were written and before the
checkpoint is saved.
"""

import os
import signal
import sys
from datetime import UTC, datetime
from pathlib import Path

from mdp.providers.alpaca import AlpacaProvider, Credentials
from mdp.schema import Timeframe
from mdp.storage import BarStore, StateStore
from mdp.update import update_series


class SelfKillingState(StateStore):
    def __init__(self, root, fatal_save):
        super().__init__(root)
        self.saves = 0
        self.fatal_save = fatal_save

    def save(self, key, coverage):
        self.saves += 1
        if self.saves == self.fatal_save:
            os.kill(os.getpid(), signal.SIGKILL)
        super().save(key, coverage)


def main():
    root, url = Path(sys.argv[1]), sys.argv[2]
    state = SelfKillingState(root, int(sys.argv[3])) if len(sys.argv) > 3 else StateStore(root)
    provider = AlpacaProvider(
        Credentials("test-key", "test-secret"),
        base_url=url,
        limit=10,
        requests_per_minute=60_000,
    )
    result = update_series(
        provider,
        BarStore(root),
        state,
        "SYNA",
        Timeframe.DAY,
        datetime(2023, 11, 1, tzinfo=UTC),
        datetime(2024, 3, 1, tzinfo=UTC),
        datetime(2024, 6, 3, tzinfo=UTC),
    )
    print(result.rows.inserted, result.rows.changed, result.rows.unchanged)


if __name__ == "__main__":
    main()
