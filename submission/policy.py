"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. The starter version runs, but it is naive on purpose:
no retry, no circuit breaker, no per-tenant limit, no load shedding. Measure
it first (`make baseline`, `make chaos`), then improve one hook at a time and
measure again. Keep every change you can justify with a number.

Rules: standard library only; do not import from vlab/; keep hook signatures.
"""
from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; justify each value in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",  # e.g. "fallback-small"; None = no fallback
    "max_attempts": 3,               # total tries per model (1 = no retry)
    "request_timeout_s": 10.0,       # per provider call
    "max_inflight": 12,              # gateway concurrency cap (C)
    "tenant_rate_per_s": 9.0,        # token-bucket refill per tenant, requests/s (C)
    "tenant_burst": 10,              # token-bucket capacity per tenant (C)
    "breaker_failure_threshold": 5,  # consecutive failures that open the breaker (B)
    "breaker_reset_s": 2.0,          # how long the breaker stays open (B)
}

TTFT_SLO_MS = 800.0
BACKOFF_BASE_S = 0.1
BACKOFF_CAP_S = 0.4
RETRY_ON_429 = False
RETRYABLE_STATUSES = frozenset({500, 502, 503, 504} | ({429} if RETRY_ON_429 else set()))

_local = threading.local()


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    `retry_after_s` is the provider's `retry-after` header when it sent a 429,
    else None. TODO: exponential backoff with full jitter, honour retry-after,
    and cap the delay so a retry never blows the TTFT SLO on its own.
    """
    if retry_after_s is not None and retry_after_s > 0:
        return float(retry_after_s) + rng.uniform(0.0, BACKOFF_BASE_S)
    ceiling = min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2 ** max(attempt - 1, 0)))
    return rng.uniform(0.0, ceiling)


def is_retryable(status: int) -> bool:
    """Which provider statuses are worth retrying? TODO: decide and justify."""
    if getattr(_local, "breaker_tripped", False):
        return False
    return status in RETRYABLE_STATUSES


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """TODO: closed -> open after N consecutive failures -> half-open after
    `reset_s` (let one probe through) -> closed on success / open on failure.
    The starter never opens, so every request keeps hammering a dead model."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self.probe_started_at: float | None = None
        self.probe_thread: int | None = None
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            t = now()
            if self.state == "closed":
                return True
            if self.state == "open":
                if t - self.opened_at < self.reset_s:
                    return False
                self.state = "half_open"
            elif self.probe_started_at is not None and t - self.probe_started_at < self.reset_s:
                return False
            self.probe_started_at = t
            self.probe_thread = threading.get_ident()
            return True

    def record(self, success: bool) -> None:
        with self.lock:
            if self.state == "closed":
                if success:
                    self.failures = 0
                else:
                    self.failures += 1
                    if self.failures >= self.failure_threshold:
                        self._open()
            elif self.state == "half_open" and threading.get_ident() == self.probe_thread:
                if success:
                    self.state = "closed"
                    self.failures = 0
                    self.probe_started_at = None
                    self.probe_thread = None
                else:
                    self._open()
            _local.breaker_tripped = self.state != "closed"

    def _open(self) -> None:
        self.state = "open"
        self.opened_at = now()
        self.failures = 0
        self.probe_started_at = None
        self.probe_thread = None


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Requests-per-second limit for one tenant. The starter allows everything.
    TODO: refill `rate_per_s` tokens per second up to `burst`; take one per
    request; must be thread-safe (the gateway is multi-threaded)."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = rate_per_s
        self.burst = burst
        self.lock = threading.Lock()
        self.tokens = float(burst)
        self.last = now()

    def allow(self) -> bool:
        with self.lock:
            t = now()
            elapsed = max(t - self.last, 0.0)
            self.last = t
            self.tokens = min(float(self.burst), self.tokens + elapsed * self.rate_per_s)
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Called before a request is admitted. Return True to answer 503 now
    (fast failure) instead of queueing a request that will miss the SLO anyway.
    `inflight` = requests currently inside the gateway; `recent_p95_ttft_ms` =
    p95 TTFT of the last ~50 completed requests (None until enough data).
    TODO: shed on CONFIG["max_inflight"] and/or on latency."""
    cap = CONFIG["max_inflight"]
    if inflight >= cap:
        return True
    if recent_p95_ttft_ms is not None and recent_p95_ttft_ms > TTFT_SLO_MS:
        return inflight >= max(cap // 2, 1)
    return False


def now() -> float:
    return time.monotonic()