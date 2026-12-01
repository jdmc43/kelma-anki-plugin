"""Thread-safe, coalescing buffer for sync progress lines.

Sync workers report progress far faster than a Qt widget can render it (one
line per batch, per file, per plan step). Delivering every line as its own
queued signal, and especially pumping the event loop from inside the slot,
recursed once per pending line and overflowed the 1 MB main-thread stack of
Anki on Windows.

Workers call `push()` from any thread; it only appends to a bounded deque and
reports whether the UI needs a wake-up (the first line after a drain). The UI
thread drains everything that accumulated in one go on a timer, so the number
of UI updates is bounded by the flush rate, not by the number of lines.

No Qt imports here so the behaviour is unit-testable without Anki.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Callable


class ProgressBuffer:
    def __init__(self, max_pending: int = 2000, clock: Callable[[], float] = time.monotonic) -> None:
        if max_pending < 1:
            raise ValueError("max_pending must be positive")
        self._clock = clock
        self._started = clock()
        self._lock = threading.Lock()
        self._pending: deque[tuple[float, str]] = deque(maxlen=max_pending)
        self._dropped = 0
        self._wake_requested = False

    def elapsed(self) -> float:
        return self._clock() - self._started

    def push(self, text: str) -> bool:
        """Queue one line. Returns True when the consumer must be woken.

        Only the first line after a drain asks for a wake-up, so a burst of
        thousands of lines produces a single cross-thread notification.
        """
        elapsed = self.elapsed()
        with self._lock:
            if len(self._pending) == self._pending.maxlen:
                self._dropped += 1  # deque drops the oldest line itself
            self._pending.append((elapsed, str(text)))
            if self._wake_requested:
                return False
            self._wake_requested = True
            return True

    def drain(self) -> tuple[list[tuple[float, str]], int]:
        """Take every pending line plus the count of lines dropped since the
        last drain. Re-arms the wake-up for the next push."""
        with self._lock:
            lines = list(self._pending)
            self._pending.clear()
            dropped = self._dropped
            self._dropped = 0
            self._wake_requested = False
        return lines, dropped


def format_lines(lines: list[tuple[float, str]], dropped: int) -> list[str]:
    out: list[str] = []
    if dropped:
        out.append(f"        … {dropped} earlier progress line{'' if dropped == 1 else 's'} skipped")
    out.extend(f"{elapsed:6.1f}s  {text}" for elapsed, text in lines)
    return out
