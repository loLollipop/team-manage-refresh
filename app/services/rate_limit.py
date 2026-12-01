"""Database-backed, fixed-window rate limiting shared by every service process."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import math
import time

from fastapi import HTTPException
from sqlalchemy import case, delete, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import RateLimitBucket


_TOO_MANY_REQUESTS_DETAIL = "请求过于频繁，请稍后再试"
_SERVICE_UNAVAILABLE_DETAIL = "服务暂时不可用，请稍后再试"


@dataclass(frozen=True)
class RateLimitRule:
    scope: str
    identity: str
    limit: int
    window_seconds: int


def _validate_and_deduplicate(rules: list[RateLimitRule]) -> list[RateLimitRule]:
    """Reject invalid configuration and ensure a duplicated rule costs one token."""
    unique: list[RateLimitRule] = []
    seen: set[RateLimitRule] = set()
    for rule in rules:
        if not isinstance(rule, RateLimitRule):
            raise ValueError("限流规则无效")
        if not rule.scope or not rule.identity:
            raise ValueError("限流范围和标识不能为空")
        if (
            isinstance(rule.limit, bool)
            or isinstance(rule.window_seconds, bool)
            or not isinstance(rule.limit, int)
            or not isinstance(rule.window_seconds, int)
            or rule.limit <= 0
            or rule.window_seconds <= 0
        ):
            raise ValueError("限流次数和窗口必须为正数")
        if rule not in seen:
            seen.add(rule)
            unique.append(rule)
    return unique


def _bucket_key(rule: RateLimitRule) -> str:
    # NUL prevents scope/identity boundary ambiguities while retaining no raw identity.
    material = rule.scope.encode("utf-8") + b"\0" + rule.identity.encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _retry_after(expires_at: float, now: float) -> int:
    return max(1, math.ceil(expires_at - now))


async def _reserve_sqlite(
    session: AsyncSession, rule: RateLimitRule, key: str, now: float
) -> bool:
    """Reserve a bucket atomically with SQLite's conflict-update primitive."""
    table = RateLimitBucket.__table__
    expires_at = now + rule.window_seconds
    statement = sqlite_insert(table).values(key=key, count=1, expires_at=expires_at)
    statement = statement.on_conflict_do_update(
        index_elements=[table.c.key],
        set_={
            "count": case((table.c.expires_at <= now, 1), else_=table.c.count + 1),
            "expires_at": case(
                (table.c.expires_at <= now, expires_at), else_=table.c.expires_at
            ),
        },
        where=or_(table.c.expires_at <= now, table.c.count < rule.limit),
    )
    result = await session.execute(statement)
    return result.rowcount == 1


async def _reserve_portable(
    session: AsyncSession, rule: RateLimitRule, key: str, now: float
) -> bool:
    """Portable fallback using conditional updates and a savepoint for insert races."""
    table = RateLimitBucket.__table__
    active_increment = update(table).where(
        table.c.key == key,
        table.c.expires_at > now,
        table.c.count < rule.limit,
    ).values(count=table.c.count + 1)
    if (await session.execute(active_increment)).rowcount == 1:
        return True

    reset_expired = update(table).where(
        table.c.key == key, table.c.expires_at <= now
    ).values(count=1, expires_at=now + rule.window_seconds)
    if (await session.execute(reset_expired)).rowcount == 1:
        return True

    try:
        async with session.begin_nested():
            session.add(RateLimitBucket(key=key, count=1, expires_at=now + rule.window_seconds))
            await session.flush()
        return True
    except IntegrityError:
        # Another writer inserted the row. Its conditional increment determines
        # whether this request gets a token; no process-local lock is involved.
        return (await session.execute(active_increment)).rowcount == 1


async def _retry_for_rejected_bucket(session: AsyncSession, key: str, now: float) -> int:
    expires_at = await session.scalar(
        select(RateLimitBucket.expires_at).where(RateLimitBucket.key == key)
    )
    # The row can only disappear through expiry cleanup in another transaction.
    # A conservative one-second response is safe if that race happens.
    return _retry_after(float(expires_at), now) if expires_at is not None else 1


async def enforce_rate_limits(db_session: AsyncSession, rules: list[RateLimitRule]) -> None:
    """Atomically consume one token from every rule or reject the request.

    The supplied business session is used only to obtain its bind.  The limiter
    always owns a separate, short-lived session and never commits or rolls back
    the caller's transaction.
    """
    unique_rules = _validate_and_deduplicate(rules)
    if not unique_rules:
        return

    bind = db_session.bind
    if bind is None:
        raise HTTPException(status_code=503, detail=_SERVICE_UNAVAILABLE_DETAIL)

    try:
        limiter_sessions = async_sessionmaker(
            bind=bind,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )
        now = time.time()
        async with limiter_sessions() as limiter_session:
            async with limiter_session.begin():
                # Bounded by active traffic: each successful request removes all
                # expired rows before it creates or extends a current bucket.
                await limiter_session.execute(
                    delete(RateLimitBucket).where(RateLimitBucket.expires_at <= now)
                )
                for rule in unique_rules:
                    key = _bucket_key(rule)
                    if limiter_session.bind.dialect.name == "sqlite":
                        reserved = await _reserve_sqlite(limiter_session, rule, key, now)
                    else:
                        reserved = await _reserve_portable(limiter_session, rule, key, now)
                    if not reserved:
                        retry_after = await _retry_for_rejected_bucket(limiter_session, key, now)
                        raise HTTPException(
                            status_code=429,
                            detail=_TOO_MANY_REQUESTS_DETAIL,
                            headers={"Retry-After": str(retry_after)},
                        )
    except HTTPException:
        raise
    except asyncio.CancelledError:
        raise
    except Exception:
        # A limiter outage must never silently allow credential guessing and
        # must not disclose database details to callers.
        raise HTTPException(status_code=503, detail=_SERVICE_UNAVAILABLE_DETAIL) from None
