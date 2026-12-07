"""Questions mybot failed to answer, kept until an answer lands.

When a bridge's answer fails (the engine signed out, out of usage, the
server down), the thread's last word from mybot is an error. The bridge
records the question here; a loop asks it again on a backoff and, once an
answer comes back, posts it in the same thread. A later answer in that
thread — the person asked again and got one — drops the record: only a
thread whose last reply errored is followed up. Records persist across
bridge restarts and are given up after a day.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

STATE_DIR = Path(os.environ.get("MYBOT_STATE_DIR") or Path(__file__).resolve().parents[1] / "state")
BACKOFF_SECONDS = (300, 600, 1200, 1800, 3600)   # after each failed retry, wait the next of these
MAX_AGE_SECONDS = 24 * 3600


class FollowUps:
    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time,
                 backoff: tuple[int, ...] = BACKOFF_SECONDS, max_age: float = MAX_AGE_SECONDS) -> None:
        self.path = Path(path)
        self.clock = clock
        self.backoff = backoff
        self.max_age = max_age
        self._lock = threading.Lock()

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # questions are private
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle, indent=1)
        os.replace(tmp, self.path)

    def add(self, key: str, item: dict[str, Any]) -> None:
        """A question in thread `key` went unanswered. A newer failure in the
        same thread replaces the older one: the latest question is the one
        the person is waiting on."""
        now = self.clock()
        with self._lock:
            data = self._load()
            data[key] = {**item, "failed_at": now, "attempts": 0, "next_at": now + self.backoff[0]}
            self._save(data)

    def drop(self, key: str) -> None:
        with self._lock:
            data = self._load()
            if data.pop(key, None) is not None:
                self._save(data)

    def due(self) -> list[tuple[str, dict[str, Any]]]:
        """Records whose next try is now; records past the age limit are
        given up (and returned with `expired` set, for the log)."""
        now = self.clock()
        out: list[tuple[str, dict[str, Any]]] = []
        with self._lock:
            data = self._load()
            expired = [k for k, v in data.items() if now - float(v.get("failed_at") or 0) > self.max_age]
            for key in expired:
                out.append((key, {**data.pop(key), "expired": True}))
            if expired:
                self._save(data)
            out.extend((k, v) for k, v in data.items() if float(v.get("next_at") or 0) <= now)
        return out

    def failed_again(self, key: str) -> None:
        now = self.clock()
        with self._lock:
            data = self._load()
            item = data.get(key)
            if item is None:
                return
            item["attempts"] = int(item.get("attempts") or 0) + 1
            item["next_at"] = now + self.backoff[min(item["attempts"], len(self.backoff) - 1)]
            self._save(data)

    def pending(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return self._load()


def follow_up_note(mention: str = "") -> str:
    """The line that opens a late answer, so it doesn't read as out of the blue."""
    lead = f"{mention} " if mention else ""
    return f"{lead}Following up: I couldn't answer this earlier, but here's my answer now.\n\n"
