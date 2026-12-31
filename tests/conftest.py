import socket
from datetime import UTC, date, datetime

import pytest

from mdp import synthetic
from mdp.storage import BarStore, StateStore

NOW = datetime(2024, 6, 3, 15, 0, tzinfo=UTC)


def at(text: str) -> datetime:
    """Parse a UTC time such as '2024-01-02' or '2024-01-02 14:30'."""
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """No test may see real keys or reach a host other than this machine."""
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)
    real_connect = socket.socket.connect

    def connect(self, address):
        if self.family != socket.AF_UNIX and address[0] not in ("127.0.0.1", "::1"):
            raise AssertionError(f"test tried to reach the network: {address}")
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)


@pytest.fixture
def store(tmp_path):
    return BarStore(tmp_path)


@pytest.fixture
def state(tmp_path):
    return StateStore(tmp_path)


@pytest.fixture(scope="session")
def daily():
    return synthetic.daily_bars("SYNA", date(2023, 11, 1), date(2024, 2, 29))
