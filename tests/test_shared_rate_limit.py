import asyncio
from pathlib import Path
import tempfile
import unittest
import sys
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models import RateLimitBucket, Setting
from app.services.rate_limit import RateLimitRule, enforce_rate_limits


class SharedRateLimitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        db_path = Path(self.temp_dir.name) / "limits.db"
        self.engine = create_async_engine(
            f"sqlite+aiosqlite:///{db_path.as_posix()}", connect_args={"timeout": 10}
        )
        self.sessions = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def enforce(self, rules):
        async with self.sessions() as session:
            await enforce_rate_limits(session, rules)

    async def test_sessions_and_services_share_persisted_quota(self):
        rule = RateLimitRule("login", "203.0.113.9", 2, 60)
        await self.enforce([rule])
        await self.enforce([rule])
        with self.assertRaises(HTTPException) as raised:
            await self.enforce([rule])
        self.assertEqual(raised.exception.status_code, 429)
        self.assertEqual(raised.exception.headers["Retry-After"], "60")

    async def test_recreating_session_factory_does_not_reset_quota(self):
        rule = RateLimitRule("redeem", "example-code", 1, 60)
        await self.enforce([rule])
        restarted_factory = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        async with restarted_factory() as session:
            with self.assertRaises(HTTPException) as raised:
                await enforce_rate_limits(session, [rule])
        self.assertEqual(raised.exception.status_code, 429)

    async def test_concurrent_requests_only_allow_limit(self):
        rule = RateLimitRule("login", "198.51.100.10", 5, 60)

        async def attempt():
            try:
                await self.enforce([rule])
                return True
            except HTTPException as error:
                self.assertEqual(error.status_code, 429)
                return False

        self.assertEqual(sum(await asyncio.gather(*(attempt() for _ in range(20)))), 5)

    async def test_separate_worker_processes_share_atomic_quota(self):
        program = """
import asyncio, sys
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from app.services.rate_limit import RateLimitRule, enforce_rate_limits
async def main():
    engine = create_async_engine(sys.argv[1], connect_args={"timeout": 10})
    sessions = async_sessionmaker(engine)
    allowed = 0
    try:
        for _ in range(5):
            async with sessions() as session:
                try:
                    await enforce_rate_limits(session, [RateLimitRule("worker-test", "shared", 7, 60)])
                    allowed += 1
                except HTTPException as error:
                    if error.status_code != 429:
                        raise
        print(allowed)
    finally:
        await engine.dispose()
asyncio.run(main())
"""
        async def worker():
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-c", program, str(self.engine.url),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=30)
            self.assertEqual(process.returncode, 0, stderr.decode("utf-8", errors="replace"))
            return int(stdout.strip())
        self.assertEqual(sum(await asyncio.gather(*(worker() for _ in range(4)))), 7)

    async def test_fixed_window_expires_without_waiting(self):
        rule = RateLimitRule("login", "198.51.100.11", 1, 10)
        with patch("app.services.rate_limit.time.time", return_value=1000.0):
            await self.enforce([rule])
            with self.assertRaises(HTTPException):
                await self.enforce([rule])
        with patch("app.services.rate_limit.time.time", return_value=1010.0):
            await self.enforce([rule])

    async def test_rejected_ip_rule_does_not_consume_global_rule(self):
        ip = RateLimitRule("login-ip", "192.0.2.4", 1, 60)
        global_rule = RateLimitRule("login-global", "all", 2, 60)
        await self.enforce([ip, global_rule])
        with self.assertRaises(HTTPException):
            await self.enforce([ip, global_rule])
        await self.enforce([RateLimitRule("login-ip", "192.0.2.5", 1, 60), global_rule])
        with self.assertRaises(HTTPException):
            await self.enforce([RateLimitRule("login-ip", "192.0.2.6", 1, 60), global_rule])

    async def test_business_session_is_not_committed_or_rolled_back(self):
        async with self.sessions() as business_session:
            business_session.add(Setting(key="uncommitted", value="keep"))
            await enforce_rate_limits(
                business_session, [RateLimitRule("login", "198.51.100.12", 1, 60)]
            )
            self.assertTrue(business_session.in_transaction())
            self.assertIsNotNone(await business_session.scalar(select(Setting).where(Setting.key == "uncommitted")))
            await business_session.rollback()

        async with self.sessions() as verification_session:
            self.assertIsNone(await verification_session.scalar(select(Setting).where(Setting.key == "uncommitted")))

    async def test_database_failure_returns_generic_503(self):
        async with self.sessions() as session:
            with patch("app.services.rate_limit.async_sessionmaker", side_effect=SQLAlchemyError("hidden")):
                with self.assertRaises(HTTPException) as raised:
                    await enforce_rate_limits(session, [RateLimitRule("login", "198.51.100.13", 1, 60)])
        self.assertEqual(raised.exception.status_code, 503)
        self.assertNotIn("hidden", raised.exception.detail)

    async def test_raw_identity_is_never_stored(self):
        identity = "super-secret-redemption-code"
        await self.enforce([RateLimitRule("redeem", identity, 1, 60)])
        async with self.sessions() as session:
            bucket = (await session.execute(select(RateLimitBucket))).scalar_one()
        self.assertNotIn(identity, bucket.key)
        self.assertEqual(len(bucket.key), 64)

    async def test_duplicate_rules_consume_once_and_invalid_limits_fail_fast(self):
        rule = RateLimitRule("login", "198.51.100.14", 1, 60)
        await self.enforce([rule, rule])
        with self.assertRaises(HTTPException):
            await self.enforce([rule])
        with self.assertRaises(ValueError):
            await self.enforce([RateLimitRule("login", "x", 0, 1)])


if __name__ == "__main__":
    unittest.main()
