"""Shared fetcher primitives.

The data-source adapters call :meth:`BaseFetcher._retry` for HTTP requests.
That method acquires a token before every attempt, including retries.  A
single ``RateLimiter`` instance should be shared by all requests made during
one initialization run so the provider limit applies to the whole run rather
than to each symbol independently.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any, TypeVar


T = TypeVar("T")


class RateLimiter:
    """Thread-safe token bucket expressed as requests per minute.

    Parameters
    ----------
    rpm:
        Sustained request rate.  ``rpm=50`` permits one request every 1.2
        seconds when using the default capacity.
    capacity:
        Maximum number of requests that can be released in a burst.  The
        default of one smooths the traffic and keeps the request count within
        a rolling 60-second window.  Set this to a larger value explicitly if
        the provider permits bursts.
    """

    def __init__(self, rpm: float = 50, capacity: float = 1) -> None:
        try:
            rpm = float(rpm)
            capacity = float(capacity)
        except (TypeError, ValueError) as exc:
            raise ValueError("rpm and capacity must be positive numbers") from exc
        if rpm <= 0:
            raise ValueError("rpm must be greater than zero")
        if capacity <= 0:
            raise ValueError("capacity must be greater than zero")

        self.rpm = rpm
        self.capacity = capacity
        self.rate_per_second = rpm / 60.0
        self._tokens = capacity
        self._updated_at = time.monotonic()
        self._lock = threading.Lock()

    def _refill(self, now: float) -> None:
        """Refill tokens up to capacity; caller must hold ``_lock``."""
        elapsed = max(0.0, now - self._updated_at)
        self._tokens = min(self.capacity, self._tokens + elapsed * self.rate_per_second)
        self._updated_at = now

    def acquire(self, tokens: float = 1) -> None:
        """Wait until ``tokens`` are available, then consume them.

        Sleeping occurs outside the lock so concurrent callers can inspect the
        bucket safely.  ``time.monotonic`` avoids issues when the wall clock
        changes while a long initialization is running.
        """
        try:
            tokens = float(tokens)
        except (TypeError, ValueError) as exc:
            raise ValueError("tokens must be a positive number") from exc
        if tokens <= 0:
            raise ValueError("tokens must be greater than zero")
        if tokens > self.capacity:
            raise ValueError("tokens cannot exceed bucket capacity")

        while True:
            with self._lock:
                now = time.monotonic()
                self._refill(now)
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return
                wait_seconds = (tokens - self._tokens) / self.rate_per_second
            # Do not hold the mutex while sleeping.  Re-check after waking to
            # account for another thread consuming the newly available token.
            time.sleep(max(0.0, wait_seconds))

    def try_acquire(self, tokens: float = 1) -> bool:
        """Consume tokens immediately when available, returning success."""
        try:
            tokens = float(tokens)
        except (TypeError, ValueError) as exc:
            raise ValueError("tokens must be a positive number") from exc
        if tokens <= 0:
            raise ValueError("tokens must be greater than zero")
        if tokens > self.capacity:
            raise ValueError("tokens cannot exceed bucket capacity")
        with self._lock:
            self._refill(time.monotonic())
            if self._tokens < tokens:
                return False
            self._tokens -= tokens
            return True

    @property
    def available_tokens(self) -> float:
        """Current token count, useful for diagnostics and tests."""
        with self._lock:
            self._refill(time.monotonic())
            return self._tokens


class BaseFetcher:
    """Base class shared by AkShare/Tushare adapters."""

    def __init__(self, rate_limiter: RateLimiter | None = None, *, rpm: float = 50) -> None:
        # The caller can inject one limiter to coordinate several fetchers.
        self.rate_limiter = rate_limiter or RateLimiter(rpm=rpm)

    def _throttle(self, tokens: float = 1) -> None:
        """Apply the shared request-rate limit."""
        self.rate_limiter.acquire(tokens)

    def _retry(
        self,
        func: Callable[..., T],
        *args: Any,
        retries: int = 3,
        retry_delay: float = 1.0,
        backoff: float = 2.0,
        **kwargs: Any,
    ) -> T:
        """Call ``func`` with bounded exponential retries.

        Every attempt consumes one token.  This matters when a transient HTTP
        error causes a retry: the retry is a new provider request and must be
        included in the shared RPM budget.
        """
        if retries < 1:
            raise ValueError("retries must be at least one")
        if retry_delay < 0 or backoff < 1:
            raise ValueError("retry_delay must be non-negative and backoff >= 1")

        delay = float(retry_delay)
        for attempt in range(retries):
            self._throttle()
            try:
                return func(*args, **kwargs)
            except Exception:
                if attempt + 1 >= retries:
                    raise
                if delay:
                    time.sleep(delay)
                delay *= backoff
        raise RuntimeError("unreachable")
