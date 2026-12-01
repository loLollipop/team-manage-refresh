import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request

from app.database import Base
from app.dependencies.auth import require_admin
from app.models import Setting
from app.routes import admin
from app.services.notification import NotificationService
from app.services.settings import settings_service


class FakeWebhookClient:
    instances = []

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        self.posts = []
        type(self).instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        return httpx.Response(200, request=httpx.Request("POST", url))


class WebhookCredentialTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.session_factory = async_sessionmaker(
            self.engine, class_=AsyncSession, expire_on_commit=False
        )
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        self.app = FastAPI()
        self.app.include_router(admin.router)

        async def test_db():
            async with self.session_factory() as session:
                yield session

        async def test_admin():
            return {"username": "admin", "is_admin": True}

        self.app.dependency_overrides[admin.get_db] = test_db
        self.app.dependency_overrides[require_admin] = test_admin
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test"
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        settings_service.clear_cache()
        await self.engine.dispose()

    async def set_settings(self, **values):
        async with self.session_factory() as session:
            session.add_all(Setting(key=key, value=value) for key, value in values.items())
            await session.commit()
        settings_service.clear_cache()

    async def get_settings(self):
        async with self.session_factory() as session:
            rows = (await session.execute(select(Setting))).scalars().all()
        return {row.key: row.value for row in rows}

    async def send_low_stock_notification(self):
        FakeWebhookClient.instances.clear()
        with patch("app.services.notification.AsyncSessionLocal", self.session_factory):
            with patch(
                "app.services.notification.team_service.get_total_available_seats",
                new=AsyncMock(return_value=0),
            ):
                with patch(
                    "app.services.notification.httpx.AsyncClient", FakeWebhookClient
                ):
                    return await NotificationService().check_and_notify_low_stock()

    async def test_notification_never_sends_admin_api_key_without_webhook_secret(self):
        await self.set_settings(
            webhook_url="https://receiver.invalid/low-stock",
            low_stock_threshold="10",
            api_key="admin-key",
        )

        self.assertTrue(await self.send_low_stock_notification())
        headers = FakeWebhookClient.instances[0].posts[0][1]["headers"]
        self.assertEqual(headers, {})
        self.assertNotIn("admin-key", headers.values())

    async def test_notification_reads_consistent_credentials_instead_of_stale_cache(self):
        await self.set_settings(
            webhook_url="https://receiver.invalid/low-stock", api_key="same-key",
            webhook_secret="same-key", low_stock_threshold="10",
        )
        settings_service._cache.update({"api_key": "old-admin", "webhook_secret": "same-key"})
        self.assertFalse(await self.send_low_stock_notification())
        self.assertEqual(FakeWebhookClient.instances, [])

    async def test_notification_uses_only_independent_webhook_secret(self):
        await self.set_settings(
            webhook_url="https://receiver.invalid/low-stock",
            low_stock_threshold="10",
            api_key="admin-key",
            webhook_secret="receiver-secret",
        )

        self.assertTrue(await self.send_low_stock_notification())
        headers = FakeWebhookClient.instances[0].posts[0][1]["headers"]
        self.assertEqual(headers, {"X-API-Key": "receiver-secret"})

    async def test_historical_matching_credentials_do_not_send_notification(self):
        await self.set_settings(
            webhook_url="https://receiver.invalid/low-stock",
            low_stock_threshold="10",
            api_key="unsafe-shared-key",
            webhook_secret="unsafe-shared-key",
        )

        self.assertFalse(await self.send_low_stock_notification())
        self.assertEqual(FakeWebhookClient.instances, [])

    async def test_legacy_request_preserves_admin_key_and_blank_secret_preserves_secret(self):
        await self.set_settings(api_key="admin-key", webhook_secret="receiver-secret")

        legacy_response = await self.client.post(
            "/admin/settings/webhook",
            json={"webhook_url": "https://receiver.invalid/one", "low_stock_threshold": 9},
        )
        self.assertEqual(legacy_response.status_code, 200)
        blank_secret_response = await self.client.post(
            "/admin/settings/webhook",
            json={
                "webhook_url": "https://receiver.invalid/two",
                "low_stock_threshold": 8,
                "api_key": "admin-key",
                "webhook_secret": "",
            },
        )
        self.assertEqual(blank_secret_response.status_code, 200)
        saved = await self.get_settings()
        self.assertEqual(saved["api_key"], "admin-key")
        self.assertEqual(saved["webhook_secret"], "receiver-secret")

    async def test_explicit_secret_clear_removes_it_without_changing_admin_key(self):
        await self.set_settings(api_key="admin-key", webhook_secret="receiver-secret")

        response = await self.client.post(
            "/admin/settings/webhook",
            json={
                "webhook_url": "https://receiver.invalid/low-stock",
                "low_stock_threshold": 10,
                "clear_webhook_secret": True,
            },
        )

        self.assertEqual(response.status_code, 200)
        saved = await self.get_settings()
        self.assertEqual(saved["api_key"], "admin-key")
        self.assertEqual(saved["webhook_secret"], "")

    async def test_admin_api_key_authentication_still_works(self):
        await self.set_settings(api_key="admin-key", webhook_secret="receiver-secret")
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/admin/teams/import",
                "headers": [(b"x-api-key", b"admin-key")],
                "session": {},
            }
        )

        with patch("app.database.AsyncSessionLocal", self.session_factory):
            user = await require_admin(request)

        self.assertEqual(user, {"username": "api_user", "is_admin": True})

    async def test_matching_webhook_and_admin_keys_are_rejected_including_admin_key_changes(self):
        await self.set_settings(api_key="old-admin-key", webhook_secret="receiver-secret")

        new_secret_response = await self.client.post(
            "/admin/settings/webhook",
            json={
                "webhook_url": "https://receiver.invalid/low-stock",
                "low_stock_threshold": 10,
                "api_key": "admin-key",
                "webhook_secret": "admin-key",
            },
        )
        changed_admin_key_response = await self.client.post(
            "/admin/settings/webhook",
            json={
                "webhook_url": "https://receiver.invalid/low-stock",
                "low_stock_threshold": 10,
                "api_key": "receiver-secret",
            },
        )

        self.assertEqual(new_secret_response.status_code, 400)
        self.assertEqual(changed_admin_key_response.status_code, 400)
        self.assertIn("不能与管理员 API Key 相同", new_secret_response.json()["error"])
        saved = await self.get_settings()
        self.assertEqual(saved["api_key"], "old-admin-key")
        self.assertEqual(saved["webhook_secret"], "receiver-secret")

    async def test_save_failure_returns_error_without_reporting_success(self):
        await self.set_settings(api_key="admin-key")
        with patch.object(settings_service, "update_settings", new=AsyncMock(return_value=False)):
            response = await self.client.post(
                "/admin/settings/webhook",
                json={
                    "webhook_url": "https://receiver.invalid/low-stock",
                    "low_stock_threshold": 10,
                    "api_key": "admin-key",
                    "webhook_secret": "receiver-secret",
                },
            )

        self.assertEqual(response.status_code, 500)
        self.assertFalse(response.json()["success"])

    async def test_new_short_api_key_is_rejected_and_random_length_key_is_accepted(self):
        response = await self.client.post("/admin/settings/webhook", json={
            "webhook_url": "", "low_stock_threshold": 10, "api_key": "123456",
        })
        self.assertEqual(response.status_code, 400)
        self.assertNotEqual((await self.get_settings()).get("api_key"), "123456")
        response = await self.client.post("/admin/settings/webhook", json={
            "webhook_url": "", "low_stock_threshold": 10, "api_key": "test-random-key-" + "a1b2c3d4" * 4,
        })
        self.assertEqual(response.status_code, 200)

    async def test_stale_cache_does_not_allow_restoring_an_old_short_key(self):
        current_key = "current-admin-key-with-at-least-32-characters"
        await self.set_settings(api_key=current_key)
        settings_service._cache["api_key"] = "old-short-key"
        response = await self.client.post("/admin/settings/webhook", json={
            "webhook_url": "", "low_stock_threshold": 10, "api_key": "old-short-key",
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual((await self.get_settings())["api_key"], current_key)


if __name__ == "__main__":
    unittest.main()
