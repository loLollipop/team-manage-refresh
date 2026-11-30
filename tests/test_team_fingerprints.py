import asyncio
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from curl_cffi import CurlOpt
from fastapi import FastAPI
import httpx
import jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.middleware.sessions import SessionMiddleware

from app.database import Base
from app.dependencies.auth import get_current_user, require_admin
from app.models import Setting, Team
from app.routes import admin
from app.services.chatgpt import ChatGPTService, chatgpt_service
from app.services.encryption import encryption_service
from app.services.settings import settings_service
from app.services.team import TeamService
from app.services.team_fingerprints import (
    DEFAULT_FINGERPRINT_PROFILE,
    FINGERPRINT_SETTING_KEY,
    FINGERPRINT_PRESETS,
    build_fingerprint_options,
    get_fingerprint_config,
    resolve_fingerprint_profile,
    save_fingerprint_config,
)


class FakeCurlSession:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.closed = False
        self.calls = []

    async def close(self):
        self.closed = True

    async def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return httpx.Response(200, json={"accessToken": "new-at"})

    async def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return httpx.Response(200, json={"access_token": "new-at", "refresh_token": "new-rt"})


class FingerprintTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.directory = tempfile.TemporaryDirectory(prefix="fingerprints-")
        self.url = f"sqlite+aiosqlite:///{(Path(self.directory.name) / 'fingerprints.db').as_posix()}"
        self.engine = create_async_engine(self.url)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.service = ChatGPTService()
        self.patch = patch("app.services.chatgpt.AsyncSession", new=FakeCurlSession)
        self.patch.start()
        self.app = FastAPI()
        self.app.add_middleware(SessionMiddleware, secret_key="test-session-key-at-least-32-characters")
        self.app.include_router(admin.router)

        async def test_db():
            async with self.sessions() as session:
                yield session

        async def test_admin():
            return {"username": "admin", "is_admin": True}

        self.app.dependency_overrides[admin.get_db] = test_db
        self.app.dependency_overrides[require_admin] = test_admin
        self.app.dependency_overrides[get_current_user] = test_admin
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.service.close()
        self.patch.stop()
        settings_service.clear_cache()
        await self.engine.dispose()
        self.directory.cleanup()

    async def save(self, mode="random", profile="chrome110"):
        response = await self.client.post("/admin/settings/fingerprint", json={"mode": mode, "profile": profile})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])
        return response.json()

    async def test_unconfigured_database_keeps_chrome110_and_does_not_write(self):
        async with self.sessions() as session:
            original = await self.service._get_session(session, "owner@example.com")
            self.assertEqual(original.kwargs["impersonate"], DEFAULT_FINGERPRINT_PROFILE)
            self.assertFalse(await save_fingerprint_config(session, "fixed", "chrome110"))
            rows = (await session.execute(select(Setting))).scalars().all()
            self.assertEqual(rows, [])
            self.assertIs(original, await self.service._get_session(session, "owner@example.com"))

    async def test_random_save_round_trips_without_seed_leak_or_reallocation(self):
        self.assertTrue((await self.save())["changed"])
        async with self.sessions() as session:
            first = await get_fingerprint_config(session)
            first_profile = resolve_fingerprint_profile(first, "Owner@Example.com")
        self.assertEqual(len(first["seed"]), 64)
        with patch.object(settings_service, "update_setting", new=AsyncMock()) as updated:
            self.assertFalse((await self.save())["changed"])
            updated.assert_not_awaited()
        for mode in ("fixed", "random"):
            await self.save(mode, "chrome136")
        async with self.sessions() as session:
            final = await get_fingerprint_config(session)
        self.assertEqual(final["seed"], first["seed"])
        self.assertEqual(resolve_fingerprint_profile(final, " owner@example.com "), first_profile)
        self.assertNotEqual(resolve_fingerprint_profile(final, "other@example.com"), first_profile)

        page = await self.client.get("/admin/settings")
        self.assertEqual(page.status_code, 200)
        self.assertIn('id="fingerprintForm"', page.text)
        self.assertIn('value="random" selected', page.text)
        self.assertNotIn(first["seed"], page.text)
        self.assertNotIn("cliproxy", page.text.lower())
        for form in ("proxyForm", "webhookForm", "tokenRefreshForm"):
            self.assertIn(f'id="{form}"', page.text)

    async def test_profile_survives_new_engine_settings_cache_and_service(self):
        await self.save()
        async with self.sessions() as session:
            first = await self.service._get_session(session, "owner@example.com")
        await self.service.close()
        settings_service.clear_cache()
        await self.engine.dispose()
        restarted = create_async_engine(self.url)
        factory = async_sessionmaker(restarted)
        service = ChatGPTService()
        try:
            async with factory() as session:
                second = await service._get_session(session, "owner@example.com")
            self.assertEqual(second.kwargs, first.kwargs)
        finally:
            await service.close()
            await restarted.dispose()

    async def test_changed_config_takes_effect_next_call_and_identical_save_keeps_session(self):
        async with self.sessions() as session:
            original = await self.service._get_session(session, "owner@example.com")
        await self.save("fixed", "chrome136")
        self.assertFalse(original.closed)
        async with self.sessions() as session:
            changed = await self.service._get_session(session, "owner@example.com")
        self.assertTrue(original.closed)
        self.assertEqual(changed.kwargs["impersonate"], "chrome136")
        self.assertFalse((await self.save("fixed", "chrome136"))["changed"])
        async with self.sessions() as session:
            self.assertIs(changed, await self.service._get_session(session, "owner@example.com"))

    async def test_other_workers_configuration_change_bypasses_stale_cache(self):
        await self.save("fixed", "chrome124")
        async with self.sessions() as session:
            old = await self.service._get_session(session, "owner@example.com")
        async with self.sessions() as session:
            row = (await session.execute(select(Setting).where(Setting.key == FINGERPRINT_SETTING_KEY))).scalar_one()
            row.value = json.dumps({"mode": "fixed", "profile": "firefox135", "seed": None})
            await session.commit()
        self.assertIn("chrome124", settings_service._cache[FINGERPRINT_SETTING_KEY])
        async with self.sessions() as session:
            new = await self.service._get_session(session, "owner@example.com")
        self.assertTrue(old.closed)
        self.assertEqual(new.kwargs["impersonate"], "firefox135")

    async def test_concurrent_first_requests_share_one_session(self):
        await self.save()
        async with self.sessions() as session:
            sessions = await asyncio.gather(*[
                self.service._get_session(session, "owner@example.com") for _ in range(5)
            ])
        self.assertTrue(all(item is sessions[0] for item in sessions))

    async def test_http_and_both_refresh_paths_share_account_profile_and_proxy(self):
        await self.save()
        async with self.sessions() as session:
            await settings_service.update_proxy_config(session, True, "socks5h://127.0.0.1:1080")
            await self.service.get_account_info("at", session, identifier="owner@example.com")
            result = await self.service.refresh_access_token_with_refresh_token(
                "rt-test-secret", "client", session, identifier="owner@example.com",
            )
            self.assertTrue(result["success"])
            result = await self.service.refresh_access_token_with_session_token(
                "st-test-secret", session, identifier="owner@example.com",
            )
            self.assertTrue(result["success"])
            curl = await self.service._get_session(session, "owner@example.com")
            config = await get_fingerprint_config(session)
        self.assertEqual(len(self.service._sessions), 1)
        options = build_fingerprint_options(resolve_fingerprint_profile(config, "owner@example.com"))
        self.assertEqual(curl.kwargs["curl_options"], options["curl_options"])
        self.assertEqual(curl.kwargs["proxies"]["all"], "socks5h://127.0.0.1:1080")
        self.assertEqual(len(curl.calls), 3)
        self.assertTrue(all("User-Agent" not in call[2]["headers"] for call in curl.calls))

    async def test_unidentified_refresh_uses_digest_key_and_random_mode_default(self):
        await self.save()
        async with self.sessions() as session:
            with self.assertLogs("app.services.chatgpt", level="INFO") as logged:
                await self.service.refresh_access_token_with_refresh_token("rt-sensitive-value", "client", session)
                await self.service.refresh_access_token_with_session_token("st-sensitive-value", session)
        self.assertNotIn("rt-sensitive", str(logged.output))
        self.assertNotIn("st-sensitive", str(logged.output))
        self.assertEqual(set(self.service._sessions), {
            "rt_" + hashlib.sha256(b"rt-sensitive-value").hexdigest(),
            "st_" + hashlib.sha256(b"st-sensitive-value").hexdigest(),
        })
        self.assertTrue(all(c.kwargs["impersonate"] == "chrome110" for c in self.service._sessions.values()))

    async def test_invalid_config_does_not_mutate_saved_setting(self):
        await self.save()
        async with self.sessions() as session:
            original = await get_fingerprint_config(session)
        for data, expected in [
            ({"mode": "per_request", "profile": "chrome110"}, 422),
            ({"mode": "fixed", "profile": "unsupported"}, 400),
        ]:
            with self.subTest(data=data):
                response = await self.client.post("/admin/settings/fingerprint", json=data)
                self.assertEqual(response.status_code, expected)
        async with self.sessions() as session:
            self.assertEqual(await get_fingerprint_config(session), original)

    async def test_settings_save_requires_admin(self):
        self.app.dependency_overrides.pop(require_admin)
        self.app.dependency_overrides[get_current_user] = lambda: None
        response = await self.client.post("/admin/settings/fingerprint", json={"mode": "random"})
        self.assertIn(response.status_code, (401, 403))
        async with self.sessions() as session:
            self.assertIsNone((await get_fingerprint_config(session))["seed"])

    async def test_failed_save_reports_error_and_keeps_previous_config(self):
        await self.save("fixed", "chrome124")
        async with self.sessions() as session:
            original = await get_fingerprint_config(session)
        with patch.object(settings_service, "update_setting", new=AsyncMock(return_value=False)):
            response = await self.client.post("/admin/settings/fingerprint", json={"mode": "random"})
        self.assertEqual(response.status_code, 500)
        self.assertFalse(response.json()["success"])
        async with self.sessions() as session:
            self.assertEqual(await get_fingerprint_config(session), original)

    async def test_import_discovers_email_before_hydration_and_passes_it_to_members(self):
        service = TeamService()
        token = jwt.encode({"email": "owner@example.com", "exp": 4000000000}, "test-key-with-at-least-32-characters", algorithm="HS256")
        responses = {
            "get_account_info": {"success": True, "accounts": [{
                "account_id": "account-import", "name": "Test", "has_active_subscription": True,
                "plan_type": "team", "subscription_plan": "team",
            }]},
            "get_members": {"success": True, "total": 1},
            "get_invites": {"success": True, "total": 0},
            "get_account_settings": {"success": True, "data": {}},
            "refresh_access_token_with_refresh_token": {"success": True, "access_token": token, "id_token": token},
        }
        from contextlib import ExitStack
        with ExitStack() as stack:
            calls = {name: stack.enter_context(patch.object(chatgpt_service, name, new=AsyncMock(return_value=result)))
                     for name, result in responses.items()}
            async with self.sessions() as session:
                result = await service.import_team_single(token, session, refresh_token="rt", client_id="client")
        self.assertTrue(result["success"], result)
        for name, mocked in calls.items():
            with self.subTest(method=name):
                self.assertEqual(mocked.await_args.kwargs["identifier"], "owner@example.com")
                self.assertIsNone(mocked.await_args.kwargs.get("team_id"))

    async def test_team_refresh_keeps_email_identity_when_rt_rotates(self):
        service = TeamService()
        token = jwt.encode({"email": "owner@example.com", "exp": 4000000000}, "test-key-with-at-least-32-characters", algorithm="HS256")
        async with self.sessions() as session:
            team = Team(email="owner@example.com", account_id="account",
                        access_token_encrypted=encryption_service.encrypt_token(token),
                        refresh_token_encrypted=encryption_service.encrypt_token("old-rt"), client_id="client")
            session.add(team)
            await session.commit()
            with patch.object(chatgpt_service, "refresh_access_token_with_refresh_token", new=AsyncMock(return_value={
                "success": True, "access_token": token, "refresh_token": "rotated-rt",
            })) as refreshed:
                self.assertEqual(await service.ensure_access_token(team, session, force_refresh=True), token)
            self.assertEqual(refreshed.await_args.kwargs["identifier"], "owner@example.com")
            self.assertEqual(refreshed.await_args.kwargs["team_id"], team.id)
            self.assertEqual(encryption_service.decrypt_token(team.refresh_token_encrypted), "rotated-rt")


class FingerprintOptionTests(unittest.TestCase):
    def test_rejects_unavailable_presets_and_out_of_range_custom_profiles(self):
        for value in ("chrome", "bad", "tls-v1-ffffffffffff", "tls-v1--1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                build_fingerprint_options(value)
        for preset in FINGERPRINT_PRESETS:
            self.assertEqual(build_fingerprint_options(preset), {"impersonate": preset})

    def test_account_profile_encodes_a_fixed_tls_extension_order(self):
        config = {"mode": "random", "profile": "chrome110", "seed": "ab" * 32}
        profile = resolve_fingerprint_profile(config, "owner@example.com")
        options = build_fingerprint_options(profile)
        self.assertEqual(options["impersonate"], "chrome136")
        self.assertEqual(options["curl_options"][CurlOpt.SSL_PERMUTE_EXTENSIONS], 0)
        self.assertEqual(profile, resolve_fingerprint_profile(config, "Owner@Example.com"))
