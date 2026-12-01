import asyncio
from contextlib import ExitStack, closing
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from cryptography.fernet import InvalidToken
import httpx
import jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.middleware.sessions import SessionMiddleware

from app.database import Base
from app.db_migrations import run_auto_migration
from app.dependencies.auth import get_current_user, require_admin
from app.models import Team
from app.routes import admin
from app.services.chatgpt import ChatGPTService, chatgpt_service
from app.services.encryption import encryption_service
from app.services.settings import settings_service
from app.services.team import TeamService
from app.services.team_fingerprints import save_fingerprint_config
from app.services.team_proxy import get_email_proxy_ciphertext, save_team_proxy


OWNER = "same-owner@example.com"
EMAILS = {1: OWNER, 2: " \t" + OWNER.upper() + "\u00a0", 3: "different@example.com"}
PROXIES = {
    1: "http://first-user:first-password@127.0.0.1:8101",
    2: "socks5h://second-user:second-password@127.0.0.1:8102",
}


class FakeCurlSession:
    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.closed = False
        self.calls = []
        self.responses = []
        self.failure = None
        type(self).instances.append(self)

    async def close(self):
        self.closed = True

    async def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if self.failure:
            raise self.failure
        if self.responses:
            return self.responses.pop(0)
        return httpx.Response(200, json={
            "items": [], "total": 0, "accounts": {}, "access_token": "new-at",
            "accessToken": "new-at", "refresh_token": "new-rt",
            "account_invites": [{"email_address": "member@example.com"}],
        })

    async def get(self, url, **kwargs):
        return await self.request("GET", url, **kwargs)

    async def post(self, url, **kwargs):
        return await self.request("POST", url, **kwargs)

    async def delete(self, url, **kwargs):
        return await self.request("DELETE", url, **kwargs)


class TeamProxyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.directory = tempfile.TemporaryDirectory(prefix="team-proxy-")
        self.path = Path(self.directory.name) / "test.db"
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{self.path.as_posix()}")
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.sessions() as session:
            session.add_all(Team(
                id=team_id, email=EMAILS[team_id], account_id=f"account-{team_id}",
                access_token_encrypted="unused-test-token", current_members=1,
                max_members=6, status="active", pool_type="welfare" if team_id == 2 else "normal",
            ) for team_id in (1, 2, 3))
            await session.commit()
            await settings_service.update_proxy_config(session, True, "http://127.0.0.1:8100")
            await save_fingerprint_config(session, "random", "chrome110")
            await save_team_proxy(session, await session.get(Team, 1), PROXIES[1])
        self.service = ChatGPTService()
        self.service.MAX_RETRIES = 1
        FakeCurlSession.instances.clear()
        self.patcher = patch("app.services.chatgpt.AsyncSession", new=FakeCurlSession)
        self.patcher.start()
        self.app = FastAPI()
        self.app.add_middleware(SessionMiddleware, secret_key="team-proxy-test-secret-at-least-32-characters")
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
        self.patcher.stop()
        settings_service.clear_cache()
        await self.engine.dispose()
        self.directory.cleanup()

    async def get_session(self, team_id):
        async with self.sessions() as session:
            identifier = (await session.get(Team, team_id)).email if team_id is not None else OWNER
            return await self.service._get_session(session, identifier, team_id=team_id)

    async def post_proxy(self, team_id, payload):
        response = await self.client.post(f"/admin/teams/{team_id}/proxy", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_same_email_teams_share_proxy_and_fingerprint_with_separate_sessions(self):
        sessions = await asyncio.gather(*(self.get_session(team_id) for team_id in (1, 2, 3, None)))
        self.assertEqual(len({id(session) for session in sessions}), 4)
        self.assertEqual([s.kwargs["proxies"]["all"] for s in sessions], [
            PROXIES[1], PROXIES[1], "http://127.0.0.1:8100", "http://127.0.0.1:8100",
        ])
        self.assertEqual(sessions[0].kwargs["curl_options"], sessions[1].kwargs["curl_options"])
        self.assertEqual(sessions[0].kwargs["curl_options"], sessions[3].kwargs["curl_options"])
        self.assertNotEqual(sessions[0].kwargs["curl_options"], sessions[2].kwargs["curl_options"])
        self.assertTrue(all(s.kwargs["impersonate"] == "chrome136" for s in sessions))
        self.assertEqual(len(self.service._sessions), 4)
        for url in PROXIES.values():
            self.assertNotIn(url, str(self.service._sessions.keys()))
            self.assertNotIn(url, str(self.service._session_proxy_signatures))

    async def test_global_disabled_keeps_overrides_and_changes_only_inheriting_sessions(self):
        first, inherited = await self.get_session(1), await self.get_session(3)
        response = await self.client.post("/admin/settings/proxy", json={"enabled": False, "proxy": ""})
        self.assertEqual(response.status_code, 200)
        self.assertIs(first, await self.get_session(1))
        self.assertFalse(first.closed)
        direct = await self.get_session(3)
        self.assertIsNone(direct.kwargs["proxies"])
        self.assertFalse(direct.kwargs["trust_env"])
        self.assertTrue(inherited.closed)
        self.assertIsNone((await self.get_session(None)).kwargs["proxies"])

    async def test_proxy_update_and_clear_replace_all_same_email_sessions_only(self):
        first, second = await self.get_session(1), await self.get_session(2)
        other_email = await self.get_session(3)
        data = await self.post_proxy(1, {"proxy": "https://127.0.0.1:8443"})
        self.assertTrue(data["changed"])
        self.assertEqual(data["same_email_count"], 2)
        self.assertFalse(first.closed)
        changed = await self.get_session(1)
        self.assertTrue(first.closed)
        self.assertEqual(changed.kwargs["proxies"]["https"], "https://127.0.0.1:8443")
        changed_second = await self.get_session(2)
        self.assertTrue(second.closed)
        self.assertEqual(changed_second.kwargs["proxies"], changed.kwargs["proxies"])
        self.assertIs(other_email, await self.get_session(3))
        await self.post_proxy(1, {"clear": True})
        inherited = await self.get_session(1)
        self.assertTrue(changed.closed)
        self.assertEqual(inherited.kwargs["proxies"]["all"], "http://127.0.0.1:8100")
        inherited_second = await self.get_session(2)
        self.assertTrue(changed_second.closed)
        self.assertEqual(inherited_second.kwargs["proxies"], inherited.kwargs["proxies"])
        self.assertIs(other_email, await self.get_session(3))

    async def test_same_or_blank_save_keeps_ciphertext_and_session_and_blank_first_save_fails(self):
        original = await self.get_session(1)
        async with self.sessions() as session:
            ciphertext = (await session.get(Team, 1)).proxy_url_encrypted
        for payload in ({"proxy": PROXIES[1]}, {"proxy": "   "}, {}):
            with self.subTest(payload=payload):
                data = await self.post_proxy(1, payload)
                self.assertFalse(data["changed"])
                self.assertIs(original, await self.get_session(1))
        async with self.sessions() as session:
            self.assertEqual((await session.get(Team, 1)).proxy_url_encrypted, ciphertext)
            self.assertNotIn("first-password", ciphertext)
        response = await self.client.post("/admin/teams/3/proxy", json={"proxy": ""})
        self.assertEqual(response.status_code, 400)
        self.assertIn("请填写", response.json()["error"])

    async def test_clearing_override_when_global_disabled_yields_direct_connection(self):
        async with self.sessions() as session:
            await settings_service.update_proxy_config(session, False, "")
        data = await self.post_proxy(1, {"clear": True})
        self.assertFalse(data["has_override"])
        self.assertEqual(data["source"], "direct")
        self.assertIsNone((await self.get_session(1)).kwargs["proxies"])

    async def test_configuration_is_encrypted_persistent_and_get_and_list_hide_credentials(self):
        with self.assertLogs("app", level="INFO") as logged:
            response = await self.client.get("/admin/teams/1/proxy")
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertTrue(data["has_override"])
            self.assertEqual(data["proxy"], "http://***:***@127.0.0.1:8101")
            for route in ("/admin/", "/admin/welfare", "/admin/teams/1/info"):
                page = await self.client.get(route)
                self.assertEqual(page.status_code, 200)
                self.assertNotIn("first-password", page.text)
                self.assertNotIn("second-password", page.text)
                self.assertNotIn("proxy_url_encrypted", page.text)
                if route != "/admin/teams/1/info":
                    self.assertIn('class="btn btn-sm btn-icon btn-minimal btn-secondary btn-team-proxy"', page.text)
                    self.assertIn('id="teamProxyUrl"', page.text)
            async with self.sessions() as session:
                await self.service._get_session(session, OWNER, team_id=1)
        self.assertNotIn("first-password", str(logged.output))
        self.assertNotIn("first-user", str(logged.output))
        await self.service.close()
        settings_service.clear_cache()
        await self.engine.dispose()
        fresh = ChatGPTService()
        try:
            async with self.sessions() as session:
                curl = await fresh._get_session(session, OWNER, team_id=1)
            self.assertEqual(curl.kwargs["proxies"]["all"], PROXIES[1])
        finally:
            await fresh.close()

    async def test_authenticated_ipv6_proxy_saves_and_reads_with_bracketed_mask(self):
        data = await self.post_proxy(3, {"proxy": "http://fixture:fixture@[::1]:8080"})
        self.assertEqual(data["proxy"], "http://***:***@[::1]:8080")
        self.assertEqual(data["effective_proxy"], "http://***:***@[::1]:8080")
        response = await self.client.get("/admin/teams/3/proxy")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["proxy"], "http://***:***@[::1]:8080")
        self.assertNotIn("fixture", response.text)
        async with self.sessions() as session:
            encrypted = (await session.get(Team, 3)).proxy_url_encrypted
        self.assertEqual(encryption_service.decrypt_token(encrypted), "http://fixture:fixture@[::1]:8080")

    async def test_supported_schemes_validation_permissions_and_missing_team(self):
        for scheme in ("http", "https", "socks5", "socks5h"):
            with self.subTest(scheme=scheme):
                await self.post_proxy(3, {"proxy": f"{scheme}://127.0.0.1:9000"})
        for payload in (
            {"proxy": "ftp://127.0.0.1:21"}, {"proxy": "http://:8080"},
            {"proxy": "socks5://127.0.0.1:bad"}, {"proxy": PROXIES[1], "clear": True},
        ):
            with self.subTest(payload=payload):
                response = await self.client.post("/admin/teams/3/proxy", json=payload)
                self.assertEqual(response.status_code, 400)
        for method in ("GET", "POST"):
            response = await self.client.request(method, "/admin/teams/999/proxy", json={})
            self.assertEqual(response.status_code, 404)
        self.app.dependency_overrides.pop(require_admin)
        for method in ("GET", "POST"):
            response = await self.client.request(method, "/admin/teams/1/proxy", json={"proxy": "http://127.0.0.1:90"})
            self.assertEqual(response.status_code, 401)

    async def test_request_resolution_does_not_commit_unrelated_business_changes(self):
        async with self.sessions() as session:
            team = await session.get(Team, 1)
            team.team_name = "uncommitted-business-change"
            with patch.object(session, "commit", wraps=session.commit) as commit:
                await self.service._get_session(session, OWNER, team_id=1)
                commit.assert_not_awaited()
            await session.rollback()
        async with self.sessions() as session:
            self.assertIsNone((await session.get(Team, 1)).team_name)

    async def test_all_remote_methods_and_refresh_fallback_keep_team_context(self):
        async with self.sessions() as session:
            calls = [
                lambda: self.service.get_members("at", "account", session, identifier=OWNER, team_id=1),
                lambda: self.service.get_invites("at", "account", session, identifier=OWNER, team_id=1),
                lambda: self.service.get_account_info("at", session, identifier=OWNER, team_id=1),
                lambda: self.service.get_account_settings("at", "account", session, identifier=OWNER, team_id=1),
                lambda: self.service.send_invite("at", "account", "member@example.com", session, identifier=OWNER, team_id=1),
                lambda: self.service.delete_invite("at", "account", "member@example.com", session, identifier=OWNER, team_id=1),
                lambda: self.service.delete_member("at", "account", "user", session, identifier=OWNER, team_id=1),
                lambda: self.service.toggle_beta_feature("at", "account", "feature", True, session, identifier=OWNER, team_id=1),
                lambda: self.service.refresh_access_token_with_session_token("st", session, identifier=OWNER, team_id=1),
            ]
            for call in calls:
                self.assertTrue((await call())["success"])
            curl = await self.service._get_session(session, OWNER, team_id=1)
            curl.responses = [httpx.Response(400, json={"error": "unsupported"}), httpx.Response(200, json={"access_token": "fallback-at"})]
            result = await self.service.refresh_access_token_with_refresh_token("rt", "client", session, identifier=OWNER, team_id=1)
            self.assertTrue(result["success"])
            self.assertEqual(result["access_token"], "fallback-at")
        self.assertEqual(len(self.service._sessions), 1)
        self.assertEqual(curl.kwargs["proxies"]["all"], PROXIES[1])
        self.assertEqual(len(curl.calls), 11)

    async def test_failed_independent_proxy_never_falls_back_and_hides_error_credentials(self):
        failed = await self.get_session(1)
        failed.failure = RuntimeError("Could not connect: " + PROXIES[1])
        async with self.sessions() as session:
            with self.assertLogs("app.services.chatgpt", level="INFO") as logged:
                result = await self.service.get_account_info("at", session, identifier=OWNER, team_id=1)
                rt = await self.service.refresh_access_token_with_refresh_token("rt", "client", session, identifier=OWNER, team_id=1)
                st = await self.service.refresh_access_token_with_session_token("st", session, identifier=OWNER, team_id=1)
        for result in (result, rt, st):
            self.assertFalse(result["success"])
            self.assertNotIn("first-password", str(result))
        self.assertNotIn("first-password", str(logged.output))
        self.assertEqual(len(FakeCurlSession.instances), 1)
        self.assertEqual(failed.kwargs["proxies"]["all"], PROXIES[1])

    async def test_corrupt_override_fails_without_fallback_and_can_be_explicitly_cleared(self):
        async with self.sessions() as session:
            team = await session.get(Team, 1)
            team.proxy_url_encrypted = "corrupt-test-ciphertext"
            await session.commit()
        for team_id in (1, 2):
            with self.subTest(team_id=team_id), self.assertRaises(InvalidToken):
                await self.get_session(team_id)
        self.assertEqual(FakeCurlSession.instances, [])
        await self.post_proxy(1, {"clear": True})
        self.assertEqual((await self.get_session(1)).kwargs["proxies"]["all"], "http://127.0.0.1:8100")

    async def test_legacy_conflict_uses_lowest_configured_id_without_writes_and_explicit_save_unifies(self):
        async with self.sessions() as session:
            second = await session.get(Team, 2)
            second.proxy_url_encrypted = encryption_service.encrypt_token(PROXIES[2])
            await session.commit()
            original_second = second.proxy_url_encrypted
            with patch.object(session, "commit", wraps=session.commit) as commit:
                canonical = await get_email_proxy_ciphertext(session, EMAILS[2])
                self.assertEqual(encryption_service.decrypt_token(canonical), PROXIES[1])
                commit.assert_not_awaited()
        curl = await self.get_session(2)
        page = await self.client.get("/admin/teams/2/proxy")
        self.assertEqual(page.json()["email"], EMAILS[2])
        self.assertEqual(page.json()["same_email_count"], 2)
        self.assertEqual(page.json()["proxy"], "http://***:***@127.0.0.1:8101")
        self.assertFalse((await self.post_proxy(2, {"proxy": ""}))["changed"])
        async with self.sessions() as session:
            self.assertEqual((await session.get(Team, 2)).proxy_url_encrypted, original_second)
        self.assertTrue((await self.post_proxy(2, {"proxy": PROXIES[1]}))["changed"])
        async with self.sessions() as session:
            first, second = await session.get(Team, 1), await session.get(Team, 2)
            self.assertEqual(first.proxy_url_encrypted, second.proxy_url_encrypted)
            self.assertEqual(first.email, EMAILS[1])
            self.assertEqual(second.email, EMAILS[2])
            self.assertIsNone((await session.get(Team, 3)).proxy_url_encrypted)
        self.assertIs(curl, await self.get_session(2))

    async def test_unconfigured_sibling_reads_group_proxy_and_can_clear_entire_group(self):
        async with self.sessions() as session:
            second = await session.get(Team, 2)
            second.proxy_url_encrypted = None
            await session.commit()
        self.assertEqual((await self.get_session(2)).kwargs["proxies"]["all"], PROXIES[1])
        self.assertFalse((await self.post_proxy(2, {}))["changed"])
        await self.post_proxy(2, {"clear": True})
        async with self.sessions() as session:
            self.assertIsNone((await session.get(Team, 1)).proxy_url_encrypted)
            self.assertIsNone((await session.get(Team, 2)).proxy_url_encrypted)

    async def test_normalization_matches_python_unicode_case_and_whitespace_without_changing_display(self):
        emails = ("Äccount@example.com", "\täCCOUNT@EXAMPLE.COM\u00a0")
        async with self.sessions() as session:
            session.add_all(Team(id=index, email=email, access_token_encrypted="unused", pool_type=pool)
                            for index, email, pool in ((4, emails[0], "normal"), (5, emails[1], "welfare")))
            await session.commit()
        data = await self.post_proxy(5, {"proxy": PROXIES[2]})
        self.assertEqual(data["same_email_count"], 2)
        async with self.sessions() as session:
            first, second = await session.get(Team, 4), await session.get(Team, 5)
            self.assertEqual(first.proxy_url_encrypted, second.proxy_url_encrypted)
            self.assertEqual((first.email, second.email), emails)
            self.assertEqual(encryption_service.decrypt_token((await session.get(Team, 1)).proxy_url_encrypted), PROXIES[1])

    async def test_group_save_and_clear_failure_are_atomic(self):
        async with self.sessions() as session:
            original = (await session.execute(select(Team.id, Team.proxy_url_encrypted).order_by(Team.id))).all()
        async with self.engine.begin() as connection:
            await connection.exec_driver_sql("""
                CREATE TRIGGER reject_fixture_proxy_update BEFORE UPDATE OF proxy_url_encrypted ON teams
                WHEN NEW.id = 2 BEGIN SELECT RAISE(ABORT, 'fixture update rejected'); END
            """)
        for payload in ({"proxy": PROXIES[2]}, {"clear": True}):
            with self.subTest(payload=payload):
                response = await self.client.post("/admin/teams/1/proxy", json=payload)
                self.assertEqual(response.status_code, 500)
                self.assertNotIn("second-password", response.text)
                async with self.sessions() as session:
                    self.assertEqual((await session.execute(select(Team.id, Team.proxy_url_encrypted).order_by(Team.id))).all(), original)

    async def test_later_import_copies_group_ciphertext_in_existing_import_transaction(self):
        service = TeamService()
        token = jwt.encode({"email": OWNER, "exp": 4000000000}, "team-test-key-at-least-32-characters", algorithm="HS256")
        replies = {
            "get_account_info": {"success": True, "accounts": [{
                "account_id": "newly-imported-account", "name": "Imported", "plan_type": "team",
                "subscription_plan": "team", "has_active_subscription": True,
            }]},
            "get_members": {"success": True, "total": 1},
            "get_invites": {"success": True, "total": 0},
            "get_account_settings": {"success": True, "data": {}},
        }
        with ExitStack() as stack:
            calls = {name: stack.enter_context(patch.object(chatgpt_service, name, new=AsyncMock(return_value=value)))
                     for name, value in replies.items()}
            async with self.sessions() as session:
                with patch.object(session, "commit", wraps=session.commit) as commit:
                    result = await service.import_team_single(token, session, id_token=token, pool_type="welfare")
                    self.assertTrue(result["success"], result)
                    self.assertEqual(commit.await_count, 1)
                imported = await session.get(Team, result["team_id"])
                self.assertEqual(imported.proxy_url_encrypted, (await session.get(Team, 1)).proxy_url_encrypted)
                self.assertEqual(imported.email, OWNER)
        for call in calls.values():
            self.assertIsNone(call.await_args.kwargs.get("team_id"))
        data = (await self.client.get(f'/admin/teams/{result["team_id"]}/proxy')).json()
        self.assertEqual(data["same_email_count"], 3)
        self.assertEqual(data["proxy"], "http://***:***@127.0.0.1:8101")

    async def test_deleting_only_configured_source_preserves_proxy_on_remaining_sibling(self):
        async with self.sessions() as session:
            (await session.get(Team, 2)).proxy_url_encrypted = None
            await session.commit()
            result = await TeamService().delete_team(1, session)
            self.assertTrue(result["success"], result)
        data = (await self.client.get("/admin/teams/2/proxy")).json()
        self.assertTrue(data["has_override"])
        self.assertEqual(data["proxy"], "http://***:***@127.0.0.1:8101")
        self.assertEqual(data["same_email_count"], 1)
        async with self.sessions() as session:
            self.assertIsNotNone((await session.get(Team, 2)).proxy_url_encrypted)

    async def test_edit_email_joins_target_group_or_global_without_carrying_old_proxy(self):
        await self.post_proxy(3, {"proxy": PROXIES[2]})
        async with self.sessions() as session:
            (await session.get(Team, 2)).proxy_url_encrypted = None
            await session.commit()
            service = TeamService()
            result = await service.update_team(1, session, email=EMAILS[3], id_token="")
            self.assertTrue(result["success"], result)
            self.assertEqual((await session.get(Team, 1)).proxy_url_encrypted, (await session.get(Team, 3)).proxy_url_encrypted)
            self.assertEqual(encryption_service.decrypt_token((await session.get(Team, 2)).proxy_url_encrypted), PROXIES[1])
            result = await service.update_team(1, session, email="new-unconfigured@example.com", id_token="")
            self.assertTrue(result["success"], result)
            self.assertIsNone((await session.get(Team, 1)).proxy_url_encrypted)
            self.assertEqual(encryption_service.decrypt_token((await session.get(Team, 3)).proxy_url_encrypted), PROXIES[2])
        self.assertEqual((await self.get_session(1)).kwargs["proxies"]["all"], "http://127.0.0.1:8100")

    async def test_cosmetic_email_change_preserves_group_proxy_and_fingerprint(self):
        old = await self.get_session(1)
        async with self.sessions() as session:
            ciphertext = (await session.get(Team, 1)).proxy_url_encrypted
            result = await TeamService().update_team(1, session, email=" \t" + OWNER.upper() + "\n", id_token="")
            self.assertTrue(result["success"], result)
            self.assertEqual((await session.get(Team, 1)).proxy_url_encrypted, ciphertext)
            self.assertEqual((await session.get(Team, 1)).email, " \t" + OWNER.upper() + "\n")
        self.assertIs(old, await self.get_session(1))

    async def test_email_edit_hydration_resolves_new_group_before_business_commit(self):
        await self.post_proxy(3, {"proxy": PROXIES[2]})
        token = jwt.encode({"email": EMAILS[3], "exp": 4000000000}, "team-test-key-at-least-32-characters", algorithm="HS256")
        service = TeamService()
        async with self.sessions() as session:
            session.autoflush = False
            team = await session.get(Team, 1)
            team.access_token_encrypted = encryption_service.encrypt_token(token)
            team.refresh_token_encrypted = encryption_service.encrypt_token("rt")
            team.client_id = "client"
            await session.commit()
            with patch.object(session, "commit", wraps=session.commit) as commit:
                async def refresh(_rt, _client, db, identifier="default", team_id=None):
                    self.assertEqual(commit.await_count, 0)
                    curl = await self.service._get_session(db, identifier, team_id=team_id)
                    self.assertEqual(curl.kwargs["proxies"]["all"], PROXIES[2])
                    return {"success": True, "access_token": token, "id_token": token}
                with patch.object(chatgpt_service, "refresh_access_token_with_refresh_token", new=refresh):
                    result = await service.update_team(1, session, email=EMAILS[3])
                self.assertTrue(result["success"], result)
                self.assertEqual(commit.await_count, 1)

    async def test_failed_email_edit_rolls_back_old_group_preservation_and_new_group_assignment(self):
        await self.post_proxy(3, {"proxy": PROXIES[2]})
        service = TeamService()
        async with self.sessions() as session:
            (await session.get(Team, 2)).proxy_url_encrypted = None
            await session.commit()
            original = (await session.execute(select(Team.id, Team.email, Team.proxy_url_encrypted).order_by(Team.id))).all()
            with patch.object(service, "_hydrate_missing_id_token", new=AsyncMock(side_effect=RuntimeError("fixture hydration failed"))):
                result = await service.update_team(1, session, email=EMAILS[3])
            self.assertFalse(result["success"])
            self.assertEqual((await session.execute(select(Team.id, Team.email, Team.proxy_url_encrypted).order_by(Team.id))).all(), original)

    async def test_edit_token_hydration_and_team_refresh_forward_team_id(self):
        service = TeamService()
        token = jwt.encode({"email": OWNER, "exp": 4000000000}, "team-test-key-at-least-32-characters", algorithm="HS256")
        async with self.sessions() as session:
            team = await session.get(Team, 1)
            team.access_token_encrypted = encryption_service.encrypt_token(token)
            team.refresh_token_encrypted = encryption_service.encrypt_token("rt")
            team.client_id = "client"
            await session.commit()
            with patch.object(chatgpt_service, "refresh_access_token_with_refresh_token", new=AsyncMock(return_value={
                "success": True, "access_token": token, "id_token": token,
            })) as refresh:
                result = await service.update_team(1, session)
                self.assertTrue(result["success"], result)
                self.assertEqual(refresh.await_args.kwargs["team_id"], 1)
                self.assertEqual(refresh.await_args.kwargs["identifier"], OWNER)
                refresh.reset_mock()
                await service.ensure_access_token(team, session, force_refresh=True)
                self.assertEqual(refresh.await_args.kwargs["team_id"], 1)

    async def test_sync_member_delete_invite_and_device_calls_forward_team_context(self):
        service = TeamService()
        replies = {
            "get_account_info": {"success": True, "accounts": [{"account_id": "account-1", "name": "Test", "plan_type": "team", "subscription_plan": "team", "has_active_subscription": True}]},
            "get_members": {"success": True, "members": [], "total": 0},
            "get_invites": {"success": True, "items": [], "total": 0},
            "get_account_settings": {"success": True, "data": {}},
            "delete_invite": {"success": True},
            "delete_member": {"success": True},
            "toggle_beta_feature": {"success": True},
        }
        with ExitStack() as stack:
            mocks = {name: stack.enter_context(patch.object(chatgpt_service, name, new=AsyncMock(return_value=value)))
                     for name, value in replies.items()}
            stack.enter_context(patch.object(service, "ensure_access_token", new=AsyncMock(return_value="at")))
            async with self.sessions() as session:
                for operation in (
                    lambda: service.sync_team_info(1, session), lambda: service.get_team_members(1, session),
                    lambda: service.revoke_team_invite(1, "member@example.com", session),
                    lambda: service.delete_team_member(1, "user", session), lambda: service.enable_device_code_auth(1, session),
                ):
                    result = await operation()
                    self.assertTrue(result["success"], result)
        for name, mocked in mocks.items():
            with self.subTest(method=name):
                self.assertTrue(mocked.await_args_list)
                for call in mocked.await_args_list:
                    self.assertEqual(call.kwargs["identifier"], OWNER)
                    self.assertEqual(call.kwargs["team_id"], 1)

    async def test_old_sqlite_migration_adds_nullable_column_idempotently_and_preserves_data(self):
        await self.engine.dispose()
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("ALTER TABLE teams DROP COLUMN proxy_url_encrypted")
            connection.commit()
        with patch("app.db_migrations.get_db_path", return_value=self.path):
            run_auto_migration()
            run_auto_migration()
        with closing(sqlite3.connect(self.path)) as connection:
            columns = [row for row in connection.execute("PRAGMA table_info(teams)") if row[1] == "proxy_url_encrypted"]
            self.assertEqual(len(columns), 1)
            self.assertEqual(columns[0][3], 0)
            self.assertEqual(connection.execute("SELECT email, proxy_url_encrypted FROM teams ORDER BY id").fetchall(), [(EMAILS[index], None) for index in (1, 2, 3)])
            connection.execute("UPDATE teams SET proxy_url_encrypted='preserved-test-value' WHERE id=1")
            connection.commit()
        with patch("app.db_migrations.get_db_path", return_value=self.path):
            run_auto_migration()
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT proxy_url_encrypted FROM teams WHERE id=1").fetchone()[0], "preserved-test-value")
