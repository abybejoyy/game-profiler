"""Per-host token bucket with AIMD, Retry-After handling, and a global concurrency cap.

Clock and sleep are injectable so tests run on a fake clock.
"""
from __future__ import annotations

import email.utils
import re
import threading
import time
from contextlib import contextmanager
from typing import Callable, Dict, Mapping, Optional

from .config import Config

# "wait 30 seconds", "retry after 12 s", "try again in 5 seconds", "throttled ... 7 seconds"
_TEXT_RE = re.compile(
    r"(?:wait|retry(?:ing)?(?:\s+after|\s+in)?|try\s+again\s+in|back\s*off(?:\s+for)?|throttl\w*[^0-9\n]{0,40})"
    r"\D{0,15}?(\d+(?:\.\d+)?)\s*(?:seconds?|secs?|s)\b", re.I)


def parse_throttle_text(text: str) -> Optional[float]:
    """Generic 'throttle text with N seconds' parser (e.g. p4 'wait N seconds')."""
    if not text:
        return None
    m = _TEXT_RE.search(text)
    return float(m.group(1)) if m else None


def parse_retry_after(headers: Optional[Mapping[str, str]] = None, status: Optional[int] = None,
                      body: str = "", now: Optional[float] = None) -> Optional[float]:
    """Seconds to wait, or None. Status is deliberately NOT required to be 429:
    Azure DevOps sends Retry-After with HTTP 200 and must be honoured.
    Order: Retry-After (seconds or HTTP-date), x-ratelimit-reset (epoch or delta, only when
    remaining is 0 or absent), then body text."""
    now = time.time() if now is None else now
    h = {str(k).lower(): str(v).strip() for k, v in (headers or {}).items()}
    ra = h.get("retry-after")
    if ra:
        try:
            return max(0.0, float(ra))
        except ValueError:
            try:
                dt = email.utils.parsedate_to_datetime(ra)
                return max(0.0, dt.timestamp() - now)
            except (TypeError, ValueError):
                pass
    reset = h.get("x-ratelimit-reset") or h.get("ratelimit-reset")
    if reset:
        remaining = h.get("x-ratelimit-remaining") or h.get("ratelimit-remaining")
        if remaining is None or remaining == "0" or status in (403, 429):
            try:
                v = float(reset)
                return max(0.0, v - now) if v > 1e9 else max(0.0, v)
            except ValueError:
                pass
    if status is None or status >= 400:   # never scrape bodies of successful responses
        return parse_throttle_text(body)
    return None


class HostLimiter:
    def __init__(self, rate: float, burst: float, max_rate: float, cfg: Config,
                 clock: Callable[[], float], sleep: Callable[[float], None]):
        self.rate = rate
        self.burst = float(burst)
        self.max_rate = max_rate
        self.cfg = cfg
        self.clock = clock
        self.sleep = sleep
        self.tokens = float(burst)
        self.last = clock()
        self.blocked_until = 0.0
        self.lock = threading.Lock()
        self.throttles = 0

    def _refill(self, now: float) -> None:
        self.tokens = min(self.burst, self.tokens + (now - self.last) * self.rate)
        self.last = now

    def acquire(self) -> float:
        """Block (via injected sleep) until a token is available. Returns seconds slept."""
        slept = 0.0
        while True:
            with self.lock:
                now = self.clock()
                self._refill(now)
                wait = max(0.0, self.blocked_until - now)
                if wait == 0.0:
                    if self.tokens >= 1.0:
                        self.tokens -= 1.0
                        return slept
                    wait = (1.0 - self.tokens) / self.rate
            self.sleep(wait)
            slept += wait

    def on_success(self) -> None:
        with self.lock:
            self.rate = min(self.max_rate, self.rate + self.cfg.aimd_increase_per_success)

    def on_throttle(self, retry_after: Optional[float] = None) -> float:
        """Multiplicative decrease plus block for Retry-After (capped by config)."""
        with self.lock:
            self.throttles += 1
            self.rate = max(self.cfg.min_rate, self.rate * self.cfg.aimd_decrease_factor)
            self.tokens = 0.0
            wait = min(retry_after if retry_after is not None else 1.0 / self.rate,
                       self.cfg.max_backoff_s)
            self.blocked_until = max(self.blocked_until, self.clock() + wait)
            return wait


class RateLimiter:
    def __init__(self, cfg: Optional[Config] = None, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.cfg = cfg or Config()
        self.clock = clock
        self.sleep = sleep
        self._hosts: Dict[str, HostLimiter] = {}
        self._lock = threading.Lock()
        # one cap across ALL repos/adapters sharing this limiter
        self._slots = threading.BoundedSemaphore(self.cfg.max_global_concurrency)

    def host(self, name: str) -> HostLimiter:
        with self._lock:
            h = self._hosts.get(name)
            if h is None:
                lim = self.cfg.host_limits.get(name) or self.cfg.host_limits["default"]
                h = HostLimiter(lim["rate"], lim["burst"], lim.get("max_rate", lim["rate"]),
                                self.cfg, self.clock, self.sleep)
                self._hosts[name] = h
            return h

    @contextmanager
    def slot(self):
        self._slots.acquire()
        try:
            yield
        finally:
            self._slots.release()

    def request(self, host: str, fn: Callable[[], tuple], max_attempts: int = 5):
        """fn() -> (result, status, headers, body_text). Retries on throttle signals."""
        h = self.host(host)
        for attempt in range(max_attempts):
            with self.slot():
                h.acquire()
                result, status, headers, body = fn()
            wait = parse_retry_after(headers, status, body or "")
            if wait is not None or status == 429:
                h.on_throttle(wait)
                continue
            h.on_success()
            return result
        raise RuntimeError("throttled after %d attempts on %s" % (max_attempts, host))
