"""In-process coordination for requests to a single upstream account.

This module deliberately has no persistence layer.  It only coordinates the
current process, so replacing a client session cannot discard an upstream
cooldown that has already been observed.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any


@dataclass
class _LockState:
    lock: asyncio.Lock
    references: int = 0


@dataclass
class _Cooldown:
    deadline: float
    status_code: int
    reason: str


class UpstreamRequestGuard:
    """Serialize per-account upstream work and retain temporary cooldowns."""

    def __init__(self, *, monotonic: Callable[[], float] | None = None) -> None:
        self._monotonic = monotonic or time.monotonic
        self._locks: dict[str, _LockState] = {}
        self._cooldowns: dict[str, _Cooldown] = {}
        self._next_prune = 0.0

    @staticmethod
    def _key(identifier: object) -> str:
        normalized = str(identifier).strip().lower()
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    @asynccontextmanager
    async def serialize(self, identifier: object) -> AsyncIterator[None]:
        """Acquire the identifier's in-process request gate.

        The reference is registered before awaiting the lock, which keeps a
        waiting task from racing lock-state cleanup.  The ``finally`` block
        also covers cancellation while waiting.
        """

        key = self._key(identifier)
        state = self._locks.get(key)
        if state is None:
            state = _LockState(lock=asyncio.Lock())
            self._locks[key] = state
        state.references += 1

        acquired = False
        try:
            await state.lock.acquire()
            acquired = True
            yield
        finally:
            if acquired:
                state.lock.release()
            state.references -= 1
            if (
                state.references == 0
                and not state.lock.locked()
                and self._locks.get(key) is state
            ):
                del self._locks[key]

    def defer(
        self,
        identifier: object,
        seconds: float,
        *,
        status_code: int = 429,
        reason: str = "请求受限",
    ) -> None:
        """Keep an identifier in cooldown for at least ``seconds`` more."""

        if status_code not in (403, 429, 503):
            raise ValueError("status_code 必须是 403、429 或 503")

        try:
            delay = float(seconds)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("seconds 必须是非负数") from exc
        if not math.isfinite(delay) or delay < 0:
            raise ValueError("seconds 必须是有限的非负数")

        key = self._key(identifier)
        now = self._monotonic()
        if now >= self._next_prune:
            self._cooldowns = {key: entry for key, entry in self._cooldowns.items() if entry.deadline > now}
            self._next_prune = now + 60
        existing = self._cooldowns.get(key)
        if existing is not None and existing.deadline <= now:
            del self._cooldowns[key]
            existing = None

        deadline = now + delay
        if existing is None or deadline > existing.deadline:
            self._cooldowns[key] = _Cooldown(
                deadline=deadline, status_code=status_code, reason=str(reason)
            )

    def cooldown(self, identifier: object) -> dict[str, Any] | None:
        """Return a local no-request result while an upstream cooldown remains."""

        key = self._key(identifier)
        cooldown = self._cooldowns.get(key)
        if cooldown is None:
            return None

        remaining = cooldown.deadline - self._monotonic()
        if remaining <= 0:
            del self._cooldowns[key]
            return None

        retry_after = math.ceil(remaining)
        return {
            "success": False,
            "status_code": cooldown.status_code,
            "error": f"上游{cooldown.reason}，剩余等待 {retry_after} 秒后重试",
            "error_code": "upstream_cooldown",
            "temporary": True,
            "request_sent": False,
            "retry_after": retry_after,
        }


_RETRY_AFTER_SECONDS = re.compile(r"^[0-9]+$")


def parse_retry_after(value: object, default: int = 60) -> int:
    """Parse a Retry-After header without imposing an arbitrary server cap."""

    if isinstance(value, int) and not isinstance(value, bool):
        return value if value >= 0 else default

    if not isinstance(value, str):
        return default

    candidate = value.strip()
    if _RETRY_AFTER_SECONDS.fullmatch(candidate):
        try:
            seconds = int(candidate)
            return seconds if math.isfinite(float(seconds)) else default
        except (ValueError, OverflowError):
            return default

    try:
        retry_at = parsedate_to_datetime(candidate)
    except (TypeError, ValueError, IndexError, OverflowError):
        return default
    if retry_at is None:
        return default
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=timezone.utc)
    else:
        retry_at = retry_at.astimezone(timezone.utc)

    seconds = (retry_at - datetime.now(timezone.utc)).total_seconds()
    return max(0, math.ceil(seconds))
