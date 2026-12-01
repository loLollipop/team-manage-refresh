import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models import Setting
from app.services.notification import _RETRY_COOLDOWN_SECONDS, NotificationService
from app.services.settings import settings_service


class StockNotificationAutomationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.session_factory = async_sessionmaker(
            self.engine, class_=AsyncSession, expire_on_commit=False
        )
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.session_factory() as session:
            session.add_all([
                Setting(key="webhook_url", value="https://receiver.invalid/low-stock"),
                Setting(key="low_stock_threshold", value="10"),
                Setting(key="webhook_secret", value="receiver-secret"),
            ])
            await session.commit()
        self.available_seats = 0

    async def asyncTearDown(self):
        settings_service.clear_cache()
        await self.engine.dispose()

    async def run_check(self, service):
        with patch("app.services.notification.AsyncSessionLocal", self.session_factory), patch(
            "app.services.notification.team_service.get_total_available_seats",
            new=AsyncMock(side_effect=lambda _session, **_kwargs: self.available_seats),
        ):
            return await service.check_and_notify_low_stock()

    async def test_concurrent_instances_send_only_once_and_persist_success(self):
        first, second, rebuilt = NotificationService(), NotificationService(), NotificationService()
        sender = AsyncMock(return_value=True)
        first.send_webhook_notification = sender
        second.send_webhook_notification = sender
        rebuilt.send_webhook_notification = sender

        results = await asyncio.gather(self.run_check(first), self.run_check(second), self.run_check(first))
        self.assertEqual(results.count(True), 1)
        self.assertEqual(sender.await_count, 1)

        self.assertFalse(await self.run_check(rebuilt))
        self.assertEqual(sender.await_count, 1)

    async def test_recovery_rearms_low_stock_notification(self):
        service = NotificationService()
        sender = AsyncMock(return_value=True)
        service.send_webhook_notification = sender

        self.assertTrue(await self.run_check(service))
        self.available_seats = 11
        self.assertFalse(await self.run_check(service))
        self.available_seats = 10
        self.assertTrue(await self.run_check(service))
        self.assertEqual(sender.await_count, 2)

    async def test_failed_delivery_waits_for_cooldown_then_retries(self):
        service = NotificationService()
        sender = AsyncMock(side_effect=[False, True])
        service.send_webhook_notification = sender

        self.assertFalse(await self.run_check(service))
        self.assertFalse(await self.run_check(service))
        self.assertEqual(sender.await_count, 1)

        later = time.time() + _RETRY_COOLDOWN_SECONDS + 1
        with patch("app.services.notification.time.time", return_value=later):
            self.assertTrue(await self.run_check(service))
        self.assertEqual(sender.await_count, 2)

    async def test_cancelled_delivery_is_cooled_down_and_can_retry(self):
        service = NotificationService()
        started = asyncio.Event()
        never = asyncio.Event()

        async def cancelled_sender(*_args, **_kwargs):
            started.set()
            await never.wait()

        service.send_webhook_notification = cancelled_sender
        task = asyncio.create_task(self.run_check(service))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        retry_sender = AsyncMock(return_value=True)
        service.send_webhook_notification = retry_sender
        self.assertFalse(await self.run_check(service))
        later = time.time() + _RETRY_COOLDOWN_SECONDS + 1
        with patch("app.services.notification.time.time", return_value=later):
            self.assertTrue(await self.run_check(service))
        self.assertEqual(retry_sender.await_count, 1)

    async def test_changed_destination_has_independent_state(self):
        service = NotificationService()
        sender = AsyncMock(return_value=True)
        service.send_webhook_notification = sender

        self.assertTrue(await self.run_check(service))
        async with self.session_factory() as session:
            setting = await session.scalar(
                select(Setting).where(Setting.key == "webhook_url")
            )
            setting.value = "https://receiver.invalid/new-low-stock"
            await session.commit()

        self.assertTrue(await self.run_check(service))
        self.assertEqual(sender.await_count, 2)

    async def test_state_read_or_claim_failure_never_sends(self):
        service = NotificationService()
        sender = AsyncMock(return_value=True)
        service.send_webhook_notification = sender
        with patch.object(service, "_read_state", new=AsyncMock(side_effect=RuntimeError("unavailable"))):
            self.assertFalse(await self.run_check(service))
        with patch.object(service, "_store_state", new=AsyncMock(return_value=False)):
            self.assertFalse(await self.run_check(service))
        sender.assert_not_awaited()

    async def test_inventory_query_failure_never_sends_a_false_zero_stock_alert(self):
        service = NotificationService()
        service.send_webhook_notification = AsyncMock(return_value=True)
        with patch("app.services.notification.AsyncSessionLocal", self.session_factory), patch(
            "app.services.notification.team_service.get_total_available_seats",
            new=AsyncMock(side_effect=RuntimeError("unavailable")),
        ) as inventory:
            self.assertFalse(await service.check_and_notify_low_stock())
        self.assertTrue(inventory.await_args.kwargs["raise_on_error"])
        service.send_webhook_notification.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
