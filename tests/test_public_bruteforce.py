import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import Depends, FastAPI, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.middleware.sessions import SessionMiddleware

from app.database import Base, get_db
from app.dependencies.auth import require_admin
from app.dependencies.rate_limit import client_identity
from app.models import Setting
from app.routes import redeem, warranty
from app.services.settings import settings_service


class PublicBruteforceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.engine = create_async_engine(
            f"sqlite+aiosqlite:///{(Path(self.directory.name) / 'limits.db').as_posix()}"
        )
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.app = FastAPI()
        self.app.add_middleware(SessionMiddleware, secret_key="test-secret")
        self.app.include_router(redeem.router)
        self.app.include_router(warranty.router)

        async def database():
            async with self.sessions() as session:
                yield session
        self.app.dependency_overrides[get_db] = database

        @self.app.get("/protected")
        async def protected(user=Depends(require_admin)):
            return user
        self.database_patch = patch("app.database.AsyncSessionLocal", self.sessions)
        self.database_patch.start()
        settings_service.clear_cache()

    async def asyncTearDown(self):
        self.database_patch.stop()
        settings_service.clear_cache()
        await self.engine.dispose()
        self.directory.cleanup()

    def client(self, peer="198.51.100.1"):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=(peer, 12345)), base_url="http://test"
        )

    async def test_changing_codes_and_forwarded_headers_cannot_bypass_verify_limit(self):
        verify = AsyncMock(return_value={"success": True, "valid": False, "reason": "invalid", "teams": []})
        with patch.object(redeem.redeem_flow_service, "verify_code_and_get_teams", verify):
            async with self.client() as client:
                for index in range(31):
                    response = await client.post("/redeem/verify", json={"code": f"guess-{index}"},
                                                 headers={"X-Forwarded-For": f"203.0.113.{index}"})
                    self.assertEqual(response.status_code, 200 if index < 30 else 429)
                self.assertGreater(int(response.headers["Retry-After"]), 0)
        self.assertEqual(verify.await_count, 30)

    async def test_confirm_budget_precedes_invitation_service(self):
        confirm = AsyncMock(return_value={"success": True, "message": "ok"})
        with patch.object(redeem.redeem_flow_service, "redeem_and_join_team", confirm):
            async with self.client() as client:
                for index in range(11):
                    response = await client.post("/redeem/confirm", json={
                        "email": f"person{index}@example.com", "code": f"CODE-{index}",
                    })
                    self.assertEqual(response.status_code, 200 if index < 10 else 429)
        self.assertEqual(confirm.await_count, 10)

    async def test_same_warranty_pair_is_throttled_across_real_sources(self):
        check = AsyncMock(return_value={"success": True, "records": []})
        with patch.object(warranty.warranty_service, "check_warranty_status", check):
            async with self.client("198.51.100.1") as first, self.client("203.0.113.2") as second:
                good = await first.post("/warranty/check", json={"email": "owner@example.com", "code": "CODE"})
                denied = await second.post("/warranty/check", json={"email": "OWNER@example.com", "code": " CODE "})
        self.assertEqual(good.status_code, 200)
        self.assertEqual(denied.status_code, 429)
        self.assertEqual(check.await_count, 1)

    async def test_renewal_errors_do_not_disclose_code_existence_or_owner(self):
        responses = []
        async with self.client() as client:
            for index, reason in enumerate(("兑换码不存在或已销毁", "非质保码不支持续期申请", "该邮箱未使用过此兑换码，无法申请续期")):
                with patch.object(warranty.warranty_service, "create_renewal_request", AsyncMock(
                    return_value={"success": False, "error": reason}
                )):
                    response = await client.post("/warranty/renewal-request", json={
                        "email": "test@example.com", "code": f"candidate-{index}",
                    })
                    self.assertEqual(response.status_code, 400)
                    responses.append(response.json())
        self.assertEqual(responses[0], responses[1])
        self.assertEqual(responses[1], responses[2])

    async def test_invalid_code_verification_does_not_disclose_previous_use(self):
        responses = []
        async with self.client() as client:
            for index, reason in enumerate(("兑换码不存在", "兑换码已被使用", "兑换码已过期")):
                with patch.object(redeem.redeem_flow_service, "verify_code_and_get_teams", AsyncMock(
                    return_value={"success": True, "valid": False, "reason": reason, "teams": []}
                )):
                    response = await client.post("/redeem/verify", json={"code": f"guess-{index}"})
                    self.assertEqual(response.status_code, 200)
                    responses.append(response.json())
        self.assertEqual(responses[0], responses[1])
        self.assertEqual(responses[1], responses[2])

    async def test_api_key_guessing_is_limited_and_rotation_ignores_stale_cache(self):
        async with self.sessions() as session:
            session.add(Setting(key="api_key", value="old-test-key"))
            await session.commit()
        settings_service._cache["api_key"] = "old-test-key"
        async with self.client() as client:
            self.assertEqual((await client.get("/protected", headers={"X-API-Key": "old-test-key"})).status_code, 200)
            async with self.sessions() as session:
                setting = (await session.scalars(select(Setting).where(Setting.key == "api_key"))).one()
                setting.value = "new-test-key"
                await session.commit()
            self.assertEqual((await client.get("/protected", headers={"X-API-Key": "old-test-key"})).status_code, 401)
            self.assertEqual((await client.get("/protected", headers={"X-API-Key": "new-test-key"})).status_code, 200)
            for index in range(57):
                self.assertEqual((await client.get("/protected", headers={"X-API-Key": f"guess-{index}"})).status_code, 401)
            response = await client.get("/protected", headers={"X-API-Key": "last-guess"})
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response.headers["Retry-After"]), 0)

    def test_ipv6_subnet_and_ipv4_mapped_addresses_share_identity(self):
        def identity(peer):
            return client_identity(Request({"type": "http", "client": (peer, 10), "headers": []}))
        self.assertEqual(identity("2001:db8:1:2::1"), identity("2001:db8:1:2::ffff"))
        self.assertEqual(identity("::ffff:192.0.2.8"), identity("192.0.2.8"))
