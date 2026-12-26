"""Bounded suggestion cache and scoring shared by the API and export paths."""
import threading
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any

from .config import Settings


@dataclass(frozen=True, slots=True)
class RankingEntry:
    count: int
    data: bytes  # One JSON page or a packed array of signed 64-bit node ids.
    diagnostics: bytes = b""

    @property
    def size(self) -> int:
        return len(self.data) + len(self.diagnostics)


class RankingCache:
    """Share work for identical requests without holding the cache lock during SQL or scoring."""

    def __init__(self, *, max_rows: int, max_bytes: int, max_entries: int = 64):
        self.max_rows, self.max_bytes, self.max_entries = max_rows, max_bytes, max_entries
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple, RankingEntry] = OrderedDict()
        self._pending: dict[tuple, Future[RankingEntry]] = {}
        self._rows = self._bytes = 0

    def get_or_build(self, key: tuple, build: Callable[[], RankingEntry], version: Callable[[], int]) -> RankingEntry:
        with self._lock:
            cached = self._entries.get(key)
            if cached is not None:
                self._entries.move_to_end(key)
                return cached
            pending = self._pending.get(key)
            if pending is None:
                self._pending[key] = work = Future()
        if pending is not None:
            return pending.result()
        try:
            entry = build()
            with self._lock:
                if key[0] == version():
                    if self._entries and next(iter(self._entries))[0] != key[0]:
                        self._entries.clear()
                        self._rows = self._bytes = 0
                    if entry.count <= self.max_rows and entry.size <= self.max_bytes:
                        self._entries[key] = entry
                        self._rows += entry.count
                        self._bytes += entry.size
                        while (len(self._entries) > self.max_entries or self._rows > self.max_rows
                               or self._bytes > self.max_bytes):
                            _, removed = self._entries.popitem(last=False)
                            self._rows -= removed.count
                            self._bytes -= removed.size
            work.set_result(entry)
            return entry
        except BaseException as exc:
            work.set_exception(exc)
            raise
        finally:
            with self._lock:
                self._pending.pop(key, None)


def score_node(row: dict[str, Any], config: Settings, weights: dict[str, float]):
    parts = {}
    if (success := row["success_rate"]) is not None:
        jitter = row["jitter"]
        parts["stability"] = success if jitter is None else success * config.jitter_target / (config.jitter_target + jitter)
    if (latency := row["latency"]) is not None:
        parts["latency"] = 100 * config.latency_target / (config.latency_target + latency)
    if (speed := row["speed"]) is not None and row["protocol"] == "cdn":
        parts["speed"] = 100 * min(1, speed / config.speed_target)
    if row["quality_score"] is not None:
        parts["quality"] = row["quality_score"]
    weight = sum(weights.get(key, 0) for key in parts)
    score = sum(weights.get(key, 0) * value for key, value in parts.items()) / weight if weight else 0
    return score, weight, parts
