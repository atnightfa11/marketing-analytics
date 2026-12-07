from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
import time
from collections import deque
from dataclasses import dataclass
from threading import Lock
from typing import Callable
from weakref import WeakSet


@dataclass
class _Bucket:
    events: deque[float]
    expires_at: float


_limiters: WeakSet = WeakSet()
CLEANUP_INTERVAL_SECONDS = 30


class EphemeralRateLimiter:
    """Process-local sliding windows with opaque keys and bounded memory.

    The random process key is separate from analytics identity secrets. Reject
    new keys at capacity instead of evicting active abuse-prevention buckets.
    """

    def __init__(self, *, max_keys: int = 10000, clock: Callable[[], float] = time.monotonic):
        if max_keys <= 0:
            raise ValueError("Rate-limit capacity must be positive")
        self._secret = secrets.token_bytes(32)
        self._buckets: dict[bytes, _Bucket] = {}
        self._max_keys = max_keys
        self._clock = clock
        self._last_cleanup = clock()
        self._lock = Lock()
        _limiters.add(self)

    def allow(self, *parts: str, limit: int, window_seconds: int = 60) -> bool:
        if limit <= 0:
            return False
        if window_seconds <= 0:
            raise ValueError("Rate-limit window must be positive")
        material = json.dumps([window_seconds, *parts], separators=(",", ":")).encode()
        key = hmac.digest(self._secret, material, hashlib.sha256)
        now = self._clock()
        with self._lock:
            if now - self._last_cleanup >= CLEANUP_INTERVAL_SECONDS:
                self._cleanup(now)
            bucket = self._buckets.get(key)
            if bucket is not None and bucket.expires_at <= now:
                del self._buckets[key]
                bucket = None
            if bucket is None:
                if len(self._buckets) >= self._max_keys:
                    self._cleanup(now)
                if len(self._buckets) >= self._max_keys:
                    return False
                bucket = _Bucket(deque(), now + window_seconds)
                self._buckets[key] = bucket
            cutoff = now - window_seconds
            while bucket.events and bucket.events[0] <= cutoff:
                bucket.events.popleft()
            bucket.events.append(now)
            # Only the latest limit+1 attempts are needed to decide admission.
            while len(bucket.events) > limit + 1:
                bucket.events.popleft()
            bucket.expires_at = now + window_seconds
            return len(bucket.events) <= limit

    def _cleanup(self, now: float) -> None:
        for key in [key for key, bucket in self._buckets.items() if bucket.expires_at <= now]:
            del self._buckets[key]
        self._last_cleanup = now

    def cleanup(self) -> None:
        with self._lock:
            self._cleanup(self._clock())

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()

    def __len__(self) -> int:
        return len(self._buckets)


async def cleanup_rate_limiters_periodically() -> None:
    while True:
        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
        for limiter in list(_limiters):
            limiter.cleanup()
