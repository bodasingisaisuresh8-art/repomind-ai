import time
from collections import OrderedDict
from typing import Any, Optional


class TTLCache:
    """Lightweight in-memory TTL cache for Phase 1.

    In Phase 3, MongoDB will provide persistent caching across restarts.
    """

    def __init__(self, ttl_seconds: int = 3600, max_size: int = 64) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_size = max_size
        self._store: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(self, key: str) -> Optional[Any]:
        entry = self._store.get(key)
        if entry is None:
            self.misses += 1
            return None

        expires_at, value = entry
        if time.monotonic() >= expires_at:
            self._store.pop(key, None)
            self.misses += 1
            return None

        # Mark as recently used
        self._store.move_to_end(key)
        self.hits += 1
        return value

    def set(self, key: str, value: Any, ttl_seconds: Optional[int] = None) -> None:
        ttl = self.ttl_seconds if ttl_seconds is None else ttl_seconds
        expires_at = time.monotonic() + max(1, ttl)

        if key in self._store:
            self._store.move_to_end(key)
        self._store[key] = (expires_at, value)

        while len(self._store) > self.max_size:
            self._store.popitem(last=False)

    def delete(self, key: str) -> None:
        self._store.pop(key, None)

    def clear(self) -> None:
        self._store.clear()

    def stats(self) -> dict[str, int]:
        # Purge expired entries before reporting count
        now = time.monotonic()
        expired_keys = [k for k, (exp, _) in self._store.items() if now >= exp]
        for k in expired_keys:
            self._store.pop(k, None)

        return {
            "entries": len(self._store),
            "hits": self.hits,
            "misses": self.misses,
        }
