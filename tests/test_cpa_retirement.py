import json
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
import httpx
import jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.database import Base
from app.dependencies.auth import get_current_user, require_admin
from app.main import http_exception_handler
from app.models import Setting, Team
from app.routes import admin, api
from app.services.settings import settings_service


class CpaRetirementTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.session_factory = async_sessionmaker(
            self.engine, class_=AsyncSession, expire_on_commit=False
        )
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        self.retired_settings = {
            "cliproxyapi_base_url": "https://retired.example.invalid",
            "cliproxyapi_api_key": "retired-test-key-must-not-render",
        }
        async with self.session_factory() as session:
            session.add_all(Setting(key=key, value=value) for key, value in self.retired_settings.items())
            session.add_all([
                Team(
                    id=team_id,
                    email=f"owner-{team_id}@example.com",
                    access_token_encrypted="unused-test-token",
                    current_members=1,
                    max_members=6,
                    status="active",
                    pool_type=pool,
                )
                for team_id, pool in [(1, "normal"), (2, "welfare")]
            ])
            await session.commit()

        self.app = FastAPI()
        self.app.include_router(admin.router)
        self.app.include_router(api.router)
        self.app.add_exception_handler(StarletteHTTPException, http_exception_handler)

        async def test_db():
            async with self.session_factory() as session:
                yield session

        async def test_admin():
            return {"username": "admin", "is_admin": True}

        self.app.dependency_overrides[admin.get_db] = test_db
        self.app.dependency_overrides[require_admin] = test_admin
        self.app.dependency_overrides[get_current_user] = test_admin
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test"
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        settings_service.clear_cache()
        await self.engine.dispose()

    async def test_all_five_credential_sharing_endpoints_return_404(self):
        for method, path in [
            ("POST", "/admin/teams/1/push-cliproxyapi"),
            ("POST", "/admin/teams/batch-push-cliproxyapi"),
            ("GET", "/admin/teams/1/export-json"),
            ("POST", "/admin/teams/batch-export-json"),
            ("POST", "/admin/settings/cliproxyapi"),
        ]:
            with self.subTest(path=path):
                response = await self.client.request(
                    method, path, json={"ids": [1], "base_url": "https://unused.invalid", "api_key": "test"}
                )
                self.assertEqual(response.status_code, 404)

    async def test_settings_do_not_read_or_expose_retired_credentials(self):
        with patch.object(settings_service, "get_setting", wraps=settings_service.get_setting) as read:
            response = await self.client.get("/admin/settings")

        self.assertEqual(response.status_code, 200)
        requested_keys = {call.args[1] for call in read.await_args_list}
        self.assertTrue(requested_keys.isdisjoint(self.retired_settings))
        self.assertTrue(set(settings_service._cache).isdisjoint(self.retired_settings))
        self.assertNotIn("cliproxy", response.text.lower())
        for value in self.retired_settings.values():
            self.assertNotIn(value, response.text)
        for form_id in ("proxyForm", "webhookForm", "tokenRefreshForm", "teamImportForm"):
            self.assertIn(f'id="{form_id}"', response.text)

        async with self.session_factory() as session:
            rows = (await session.execute(
                select(Setting).where(Setting.key.in_(self.retired_settings))
            )).scalars().all()
            self.assertEqual({row.key: row.value for row in rows}, self.retired_settings)

    async def test_normal_and_welfare_dashboards_keep_import_refresh_and_device_controls(self):
        for path in ("/admin/", "/admin/welfare"):
            with self.subTest(path=path):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("cliproxy", response.text.lower())
                self.assertNotIn("btn-export-team-json", response.text)
                self.assertNotIn("btnBatchExportJson", response.text)
                self.assertIn("btn-enable-device-auth", response.text)
                self.assertIn("btn-refresh-team", response.text)
                self.assertIn('id="jsonImportFile"', response.text)
                self.assertIn('id="batchImportForm"', response.text)
                self.assertIn('name="clientId"', response.text)

    async def test_single_json_and_text_imports_keep_their_parsers_and_pool(self):
        token = jwt.encode({"email": "import@example.com"}, "test-signing-key-with-at-least-32-bytes", algorithm="HS256")
        result = {
            "success": True,
            "team_id": 3,
            "email": "import@example.com",
            "message": "imported",
            "error": None,
        }
        for payload, expected_token, expected_pool in [
            ({"import_type": "single", "access_token": "at-single", "client_id": "app_test", "pool_type": "normal"}, "at-single", "normal"),
            ({"import_type": "json", "content": json.dumps({"metadata": {"token": {"access_token": "at-json", "client_id": "app_test"}}}), "pool_type": "welfare"}, "at-json", "welfare"),
            ({"import_type": "batch", "content": f"import@example.com----{token}----app_test", "pool_type": "normal"}, token, "normal"),
        ]:
            with self.subTest(import_type=payload["import_type"]):
                with patch.object(admin.team_service, "import_team_single", new=AsyncMock(return_value=result)) as imported:
                    response = await self.client.post("/admin/teams/import", json=payload)
                self.assertEqual(response.status_code, 200)
                imported.assert_awaited_once()
                self.assertEqual(imported.await_args.kwargs["access_token"], expected_token)
                self.assertEqual(imported.await_args.kwargs["client_id"], "app_test")
                self.assertEqual(imported.await_args.kwargs["pool_type"], expected_pool)
                if payload["import_type"] == "single":
                    self.assertTrue(response.json()["success"])
                else:
                    events = [json.loads(line) for line in response.text.splitlines()]
                    self.assertEqual(events[-1]["type"], "finish")
                    self.assertEqual(events[-1]["success_count"], 1)

    async def test_oauth_token_refresh_and_device_auth_routes_remain_available(self):
        response = await self.client.post("/admin/oauth/openai/authorize", json={"client_id": "app_test"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])
        self.assertEqual(response.json()["data"]["client_id"], "app_test")

        response = await self.client.post("/admin/oauth/openai/parse-callback", json={
            "callback_text": json.dumps({"access_token": "at-callback", "refresh_token": "rt-callback", "client_id": "app_test"})
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["refresh_token"], "rt-callback")

        with patch.object(api.team_service, "sync_team_info", new=AsyncMock(return_value={"success": True})) as refresh:
            response = await self.client.get("/api/teams/1/refresh?force=true")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])
        self.assertTrue(refresh.await_args.kwargs["force_refresh"])

        with patch.object(admin.team_service, "enable_device_code_auth", new=AsyncMock(return_value={"success": True})) as enable:
            response = await self.client.post("/admin/teams/1/enable-device-auth")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])
        self.assertEqual(enable.await_args.kwargs["team_id"], 1)

    async def test_proxy_and_webhook_settings_can_still_be_saved(self):
        response = await self.client.post("/admin/settings/proxy", json={"enabled": False, "proxy": ""})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])
        response = await self.client.post("/admin/settings/webhook", json={
            "webhook_url": "https://webhook.example.invalid",
            "low_stock_threshold": 7,
            "api_key": "test-admin-integration-key-1234567890",
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])
        async with self.session_factory() as session:
            self.assertEqual(await settings_service.get_setting(session, "webhook_url"), "https://webhook.example.invalid")
            self.assertEqual(await settings_service.get_setting(session, "low_stock_threshold"), "7")
