"""HTTP GET with request pacing, retries and exponential backoff."""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable, Mapping
from typing import Any

import httpx

from mdp.errors import ProviderError

log = logging.getLogger(__name__)

RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
MAX_WAIT = 65.0  # The rate limit window is one minute.


class PacedClient:
    """Issues requests at an even pace and retries those that can succeed later.

    Even spacing never exceeds the per-minute quota, whatever minute the server counts from. A
    token bucket with a burst could spend up to two quotas around a minute boundary.
    """

    def __init__(
        self,
        client: httpx.Client,
        requests_per_minute: int,
        max_attempts: int = 6,
        backoff: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        if requests_per_minute < 1 or max_attempts < 1:
            raise ValueError("requests_per_minute and max_attempts must be positive")
        self._client = client
        self._interval = 60.0 / requests_per_minute
        self._max_attempts = max_attempts
        self._backoff = backoff
        self._sleep = sleep
        self._monotonic = monotonic
        self._wall_clock = wall_clock
        self._next_slot = 0.0

    def get_json(self, url: str, params: Mapping[str, str]) -> dict[str, Any]:
        for attempt in range(1, self._max_attempts + 1):
            self._wait_for_slot()
            reset: str | None = None
            try:
                response = self._client.get(url, params=dict(params))
            except httpx.TransportError as error:
                problem = f"{type(error).__name__}: {error}"
            else:
                if response.is_success:
                    return _decode(response)
                problem = f"HTTP {response.status_code}: {_message(response)}"
                if response.status_code not in RETRY_STATUS:
                    raise ProviderError(problem)
                if response.status_code == 429:
                    reset = response.headers.get("X-RateLimit-Reset")
            if attempt < self._max_attempts:
                delay = self._delay(attempt, reset)
                log.warning("%s; attempt %d, next in %.1f s", problem, attempt, delay)
                self._sleep(delay)
        raise ProviderError(f"gave up after {self._max_attempts} attempts: {problem}")

    def _wait_for_slot(self) -> None:
        now = self._monotonic()
        if now < self._next_slot:
            self._sleep(self._next_slot - now)
        self._next_slot = max(now, self._next_slot) + self._interval

    def _delay(self, attempt: int, reset: str | None) -> float:
        # Jitter keeps several clients that failed together from retrying together.
        delay = self._backoff * 2 ** (attempt - 1) * random.uniform(0.5, 1.0)  # noqa: S311
        if reset is not None and reset.isdigit():
            delay = max(delay, int(reset) - self._wall_clock())
        return min(delay, MAX_WAIT)


def _decode(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError as error:
        raise ProviderError("the server returned a body that is not JSON") from error
    if not isinstance(body, dict):
        raise ProviderError("the server returned JSON that is not an object")
    return body


def _message(response: httpx.Response) -> str:
    try:
        return str(response.json()["message"])
    except (ValueError, KeyError, TypeError):
        return response.text[:200]
