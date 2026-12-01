import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

from app.services.upstream_guard import UpstreamRequestGuard, parse_retry_after


class _Clock:
    def __init__(self, value=0.0):
        self.value = value

    def __call__(self):
        return self.value


class UpstreamRequestGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_normalized_same_identity_never_overlaps(self):
        guard = UpstreamRequestGuard()
        entered_first = asyncio.Event()
        release_first = asyncio.Event()
        second_entered = asyncio.Event()
        active = 0
        max_active = 0

        async def first():
            nonlocal active, max_active
            async with guard.serialize("  ACCOUNT@example.com "):
                active += 1
                max_active = max(max_active, active)
                entered_first.set()
                await release_first.wait()
                active -= 1

        async def second():
            nonlocal active, max_active
            await entered_first.wait()
            async with guard.serialize("account@EXAMPLE.com"):
                active += 1
                max_active = max(max_active, active)
                second_entered.set()
                active -= 1

        first_task = asyncio.create_task(first())
        await entered_first.wait()
        second_task = asyncio.create_task(second())
        await asyncio.sleep(0)
        self.assertFalse(second_entered.is_set())
        release_first.set()
        await asyncio.gather(first_task, second_task)
        self.assertEqual(max_active, 1)
        self.assertEqual(guard._locks, {})

    async def test_different_identities_can_run_concurrently(self):
        guard = UpstreamRequestGuard()
        both_entered = asyncio.Event()
        release = asyncio.Event()
        active = 0
        max_active = 0

        async def work(identifier):
            nonlocal active, max_active
            async with guard.serialize(identifier):
                active += 1
                max_active = max(max_active, active)
                if active == 2:
                    both_entered.set()
                await release.wait()
                active -= 1

        tasks = [asyncio.create_task(work(value)) for value in ("one", "two")]
        await asyncio.wait_for(both_entered.wait(), timeout=1)
        release.set()
        await asyncio.gather(*tasks)
        self.assertEqual(max_active, 2)

    async def test_cancelled_waiter_does_not_leak_lock_state(self):
        guard = UpstreamRequestGuard()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def holder():
            async with guard.serialize("account"):
                entered.set()
                await release.wait()

        async def waiter():
            async with guard.serialize(" ACCOUNT "):
                self.fail("cancelled waiter acquired the lock")

        holder_task = asyncio.create_task(holder())
        await entered.wait()
        waiter_task = asyncio.create_task(waiter())
        await asyncio.sleep(0)
        waiter_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter_task
        release.set()
        await holder_task
        self.assertEqual(guard._locks, {})

    def test_cooldown_is_kept_and_expired_entries_are_removed(self):
        clock = _Clock(10.0)
        guard = UpstreamRequestGuard(monotonic=clock)
        guard.defer(" Account ", 5.1, status_code=503, reason="服务繁忙")
        guard.defer("account", 2, status_code=429)

        blocked = guard.cooldown("ACCOUNT")
        self.assertEqual(blocked["status_code"], 503)
        self.assertEqual(blocked["retry_after"], 6)
        self.assertIn("剩余等待 6 秒", blocked["error"])
        self.assertFalse(blocked["request_sent"])

        clock.value = 15.0
        self.assertEqual(guard.cooldown("account")["retry_after"], 1)
        clock.value = 15.1
        self.assertIsNone(guard.cooldown("account"))
        self.assertEqual(guard._cooldowns, {})


class ParseRetryAfterTests(unittest.TestCase):
    def test_parses_nonnegative_integer_without_truncating(self):
        self.assertEqual(parse_retry_after(" 987654 "), 987654)
        self.assertEqual(parse_retry_after("0"), 0)

    def test_parses_http_date_and_handles_past_or_invalid_values(self):
        future = datetime.now(timezone.utc) + timedelta(seconds=30)
        parsed = parse_retry_after(format_datetime(future, usegmt=True))
        self.assertGreaterEqual(parsed, 29)
        self.assertLessEqual(parsed, 30)

        past = format_datetime(
            datetime.now(timezone.utc) - timedelta(seconds=1), usegmt=True
        )
        self.assertEqual(parse_retry_after(past), 0)
        self.assertEqual(parse_retry_after("not-a-date", default=17), 17)
