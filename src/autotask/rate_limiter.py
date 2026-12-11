"""Track the shared Autotask request budget using ThresholdInformation."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from time import monotonic

import httpx

from autotask.exceptions import AutotaskBudgetError

logger = logging.getLogger(__name__)

_REFRESH_SECONDS = 60
_BULK_PERCENT = 80
_STOP_PERCENT = 90


@dataclass(frozen=True)
class ThresholdReading:
    threshold: int
    timeframe: int
    count: int
    observed_at: float

    @classmethod
    def from_payload(cls, payload: object) -> ThresholdReading:
        if not isinstance(payload, dict):
            raise ValueError("Expected a ThresholdInformation object")
        threshold = payload.get("externalRequestThreshold")
        timeframe = payload.get("requestThresholdTimeframe")
        count = payload.get(
            "currentTimeframeRequestCount", payload.get("currentTimeFrameRequestCount")
        )
        if (
            type(threshold) is not int
            or threshold <= 0
            or type(timeframe) is not int
            or timeframe <= 0
            or type(count) is not int
            or count < 0
        ):
            raise ValueError("Invalid ThresholdInformation values")
        return cls(threshold, timeframe, count, monotonic())

    def current(self) -> bool:
        """Whether the window this reading counted (minutes) can still hold its requests."""
        return monotonic() - self.observed_at < self.timeframe * 60

    def usage(self) -> dict[str, int | float]:
        return {
            "externalRequestThreshold": self.threshold,
            "requestThresholdTimeframe": self.timeframe,
            "currentTimeframeRequestCount": self.count,
            "percentage": self.count / self.threshold * 100,
            "age_seconds": monotonic() - self.observed_at,
        }


class RateLimiter:
    """Refresh account usage and reserve capacity for local requests."""

    def __init__(self) -> None:
        self._refresh_lock = asyncio.Lock()
        self._last_attempt: float | None = None
        self._last_result: ThresholdReading | None = None
        self._reading: ThresholdReading | None = None
        self._requests_started = 0
        self._requests_in_flight = 0
        self._requests_at_reading = 0

    async def refresh(
        self, fetch: Callable[[], Awaitable[object]], *, force: bool = False
    ) -> ThresholdReading | None:
        """Reuse recent attempts, including failures, across concurrent callers."""
        last_attempt = self._last_attempt
        async with self._refresh_lock:
            if force:
                # A 429 needs a new reading unless one arrived while waiting for the lock.
                due = last_attempt == self._last_attempt
            else:
                due = (
                    self._last_attempt is None
                    or monotonic() - self._last_attempt >= _REFRESH_SECONDS
                )
            if due:
                # Requests in flight or sent during the refresh may be absent from its count.
                requests_at_start = self._requests_started - self._requests_in_flight
                self._last_result = None
                try:
                    reading = ThresholdReading.from_payload(await fetch())
                except (httpx.HTTPError, ValueError) as exc:
                    logger.warning("Autotask ThresholdInformation refresh failed (%s)", exc)
                    self._requests_started += 1
                else:
                    self._last_result = self._reading = reading
                    self._requests_at_reading = requests_at_start
                # Not reached when this caller is cancelled: the next waiter then refreshes.
                self._last_attempt = monotonic()
            return self._last_result if force else self._reading

    def check(self, *, bulk: bool) -> None:
        """Refuse a request when its budget is exhausted.

        With no reading from the current window, requests run: when refreshes keep failing, an
        old high count must not block the client for good.
        """
        if self._reading is None or not self._reading.current():
            return
        count = self._reading.count + self._requests_started - self._requests_at_reading
        percentage = count / self._reading.threshold * 100
        limit = _BULK_PERCENT if bulk else _STOP_PERCENT
        if percentage >= limit:
            raise AutotaskBudgetError(
                f"Autotask request budget at {count}/{self._reading.threshold} ({percentage:g}%). "
                f"{'Bulk requests' if bulk else 'Requests'} are paused at {limit}% usage."
            )

    @contextmanager
    def reserve(self) -> Iterator[None]:
        """Check and count the request immediately before sending."""
        self.check(bulk=False)
        self._requests_started += 1
        self._requests_in_flight += 1
        try:
            yield
        finally:
            self._requests_in_flight -= 1
