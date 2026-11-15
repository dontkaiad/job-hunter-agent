"""Transient Telegram/network failures: not an alert per error, but a counter and one alert per burst.

aiogram reports connection drops (TelegramNetworkError, TelegramRetryAfter, TelegramServerError,
aiohttp client errors) to the global error handler. They happen a few times an hour, nothing breaks
and the polling loop reconnects by itself. So such an error is only COUNTED (per class, per UTC day,
in /tmp/ops_transient.json, which the host monitor's daily pulse reads for this container), and:
  * one alert "Telegram API unstable" when 5 or more happened within 10 minutes;
  * "recovered" once 10 quiet minutes have passed after that (``tick()`` is called from the heartbeat).
No exception text anywhere: class names and numbers only.
"""

from __future__ import annotations

import json
import os
import time
from collections import Counter, deque
from typing import Callable, Deque, Optional, Tuple

COUNTERS_PATH = "/tmp/ops_transient.json"
WINDOW_SECONDS = 600.0          # the window in which a burst is counted
BURST_COUNT = 5                 # this many errors in the window = one alert
QUIET_SECONDS = 600.0           # this much quiet before "recovered"

# Class names along the MRO. aiogram: TelegramNetworkError (and its subclasses), TelegramServerError,
# TelegramRetryAfter; aiohttp / httpx / stdlib connection errors.
TRANSIENT_NAMES = frozenset({
    "TelegramNetworkError", "TelegramServerError", "TelegramRetryAfter",
    "ClientConnectorError", "ClientConnectionError", "ClientOSError", "ServerDisconnectedError",
    "ServerTimeoutError", "ConnectionResetError", "TimeoutError", "ReadTimeout", "ConnectTimeout",
    "ReadError", "ConnectError", "RemoteProtocolError", "PoolTimeout",
})
# Never transient even if a library derives them from a network class: these are OUR bugs or a
# broken setup (a message too long, broken markup, a revoked token, a second poller), always alerted.
NEVER_TRANSIENT = frozenset({
    "TelegramBadRequest", "TelegramForbiddenError", "TelegramUnauthorizedError",
    "TelegramConflictError", "TelegramNotFound", "TelegramMigrateToChat", "TelegramEntityTooLarge",
    "BadRequest", "Forbidden", "InvalidToken", "Conflict", "ChatMigrated",
})
TRANSIENT_MARKERS = ("Bad Gateway", "Request timeout error", "Read timed out")

Action = Tuple[str, str, str, str]      # (emoji, template word, title, italic line)


def is_transient(exc: BaseException) -> bool:
    if any(c.__name__ in NEVER_TRANSIENT for c in type(exc).__mro__):
        return False
    if any(c.__name__ in TRANSIENT_NAMES for c in type(exc).__mro__):
        return True
    text = str(exc)[:300]               # compared only, never leaves this function
    return any(m in text for m in TRANSIENT_MARKERS)


def _top(counts: Counter, n: int = 3) -> str:
    return ", ".join(f"{name} ×{c}" for name, c in counts.most_common(n))


class TransientTracker:
    def __init__(self, path: str = COUNTERS_PATH, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self.clock = clock
        self.events: Deque = deque()            # (time, class) within the last window
        self.alerted = False
        self.last_event = 0.0
        self.incident: Counter = Counter()      # classes since the burst began
        self.day: Optional[str] = None
        self.counts: Counter = Counter()
        self.prev_day: Optional[str] = None
        self.prev_counts: Counter = Counter()
        self._load()

    # ---------- per-day counters ----------
    @staticmethod
    def _today(now: float) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(now))

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as fh:
                d = json.load(fh)
            self.day, self.prev_day = d.get("day"), d.get("prev_day")
            self.counts, self.prev_counts = Counter(d.get("counts") or {}), Counter(d.get("prev_counts") or {})
        except Exception:  # noqa: BLE001 — no file or a broken one: start from zero
            pass

    def _roll(self, now: float) -> bool:
        """Move to a new UTC day. True when the day changed (the file must be rewritten)."""
        today = self._today(now)
        if self.day is None:
            self.day = today
            return False
        if today != self.day:
            self.prev_day, self.prev_counts = self.day, self.counts
            self.day, self.counts = today, Counter()
            return True
        return False

    def _save(self) -> None:
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"day": self.day, "counts": dict(self.counts),
                           "prev_day": self.prev_day, "prev_counts": dict(self.prev_counts)}, fh)
            os.replace(tmp, self.path)
        except Exception:  # noqa: BLE001 — a counter is not worth a failure of the bot
            pass

    # ---------- events ----------
    def record(self, exc: BaseException) -> Optional[Action]:
        """Count a transient error. Returns an alert the first time the burst reaches the threshold."""
        now = self.clock()
        name = type(exc).__name__
        self._roll(now)
        self.counts[name] += 1
        self._save()
        self.events.append((now, name))
        while self.events and now - self.events[0][0] > WINDOW_SECONDS:
            self.events.popleft()
        self.last_event = now
        if self.alerted:
            self.incident[name] += 1
            return None
        if len(self.events) >= BURST_COUNT:
            self.alerted = True
            self.incident = Counter(n for _, n in self.events)
            return ("\U0001f7e0", "warning",
                    f"Telegram API нестабилен: {len(self.events)} сетевых ошибок за 10 мин", _top(self.incident))
        return None

    def tick(self) -> Optional[Action]:
        """Called from the heartbeat loop. "Recovered" after QUIET_SECONDS of silence."""
        now = self.clock()
        if self._roll(now):
            self._save()
        if self.alerted and now - self.last_event >= QUIET_SECONDS:
            self.alerted = False
            total = sum(self.incident.values())
            top = _top(self.incident)
            self.incident = Counter()
            self.events.clear()
            return ("\U0001f7e2", "recovered",
                    f"Telegram/сеть снова в норме (тихо {int(QUIET_SECONDS // 60)} мин)",
                    f"за время сбоя {total} ошибок: {top}")
        return None


_tracker: Optional[TransientTracker] = None


def tracker() -> TransientTracker:
    """The process-wide tracker (created on first use, so importing this module does no I/O)."""
    global _tracker
    if _tracker is None:
        _tracker = TransientTracker()
    return _tracker
