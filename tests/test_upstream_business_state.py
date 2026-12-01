"""Business-state regression coverage for temporary upstream failures.

These tests deliberately use in-memory/temporary SQLite and remote doubles only.
"""

import time
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import jwt
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models import RedemptionAttempt, RedemptionCode, RedemptionRecord, Team
from app.services.encryption import encryption_service
from app.services.team import TeamService
from app.services.chatgpt import ChatGPTService

# Keep the pending-flow test double and its isolated temporary-SQLite helpers in
# one place without inheriting its TestCase (which would duplicate its collection).
try:
    import tests.test_redeem_pending as redeem_pending
except ModuleNotFoundError:  # pytest may put tests/ directly on sys.path.
    import test_redeem_pending as redeem_pending


def token(email="owner@example.com", *, expired=False, serial="state"):
    return jwt.encode(
        {"email": email, "jti": serial, "exp": int(time.time()) + (-3600 if expired else 3600)},
        "upstream-business-state-test-key",
        algorithm="HS256",
    )


class TeamUpstreamBusinessStateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.service = TeamService()

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def make_team(self, session, *, access_token=None, refresh_token="rt", session_token="st"):
        team = Team(
            email="owner@example.com",
            account_id="account-1",
            access_token_encrypted=encryption_service.encrypt_token(access_token or token()),
            refresh_token_encrypted=encryption_service.encrypt_token(refresh_token) if refresh_token else None,
            session_token_encrypted=encryption_service.encrypt_token(session_token) if session_token else None,
            client_id="client",
            current_members=1,
            max_members=6,
            status="error",
            error_count=2,
        )
        session.add(team)
        await session.commit()
        return team

    async def test_handle_api_error_keeps_business_state_for_temporary_429_and_503(self):
        cases = (
            {"success": False, "temporary": True, "error": "transient"},
            {"success": False, "status_code": 429, "error": "rate limited"},
            {"success": False, "status_code": 503, "error": "unavailable"},
        )
        async with self.sessions() as session:
            team = await self.make_team(session)
            credentials = (
                team.access_token_encrypted,
                team.refresh_token_encrypted,
                team.session_token_encrypted,
            )
            for payload in cases:
                with self.subTest(payload=payload):
                    self.assertTrue(await self.service._handle_api_error(payload, team, session))
                    self.assertEqual((team.status, team.error_count), ("error", 2))
                    self.assertEqual(
                        (team.access_token_encrypted, team.refresh_token_encrypted, team.session_token_encrypted),
                        credentials,
                    )

    async def test_temporary_refresh_token_failure_does_not_try_session_token_or_expire_team(self):
        async with self.sessions() as session:
            team = await self.make_team(session, access_token=token(expired=True))
            credentials = (
                team.access_token_encrypted,
                team.refresh_token_encrypted,
                team.session_token_encrypted,
            )
            session_refresh = AsyncMock()
            with (
                patch.object(
                    self.service.chatgpt_service,
                    "refresh_access_token_with_refresh_token",
                    new=AsyncMock(return_value={"success": False, "temporary": True, "status_code": 429}),
                ),
                patch.object(
                    self.service.chatgpt_service,
                    "refresh_access_token_with_session_token",
                    new=session_refresh,
                ),
            ):
                self.assertIsNone(await self.service.ensure_access_token(team, session, force_refresh=True))
            session_refresh.assert_not_awaited()
            self.assertEqual((team.status, team.error_count), ("error", 2))
            self.assertEqual(
                (team.access_token_encrypted, team.refresh_token_encrypted, team.session_token_encrypted),
                credentials,
            )

    async def test_sync_429_does_not_mark_team_expired(self):
        async with self.sessions() as session:
            team = await self.make_team(session, access_token=token())
            credentials = (team.access_token_encrypted, team.refresh_token_encrypted, team.session_token_encrypted)
            with patch.object(
                self.service.chatgpt_service,
                "get_account_info",
                new=AsyncMock(return_value={"success": False, "temporary": True, "status_code": 429}),
            ):
                result = await self.service.sync_team_info(team.id, session)
            self.assertTrue(result["temporary"])
            self.assertEqual((team.status, team.error_count), ("error", 2))
            self.assertEqual((team.access_token_encrypted, team.refresh_token_encrypted, team.session_token_encrypted), credentials)

    async def test_concurrent_token_maintenance_persists_one_rotated_result(self):
        self.service.chatgpt_service = ChatGPTService()
        entered, release = asyncio.Event(), asyncio.Event()
        new_at = token(serial="rotated")

        async def post(*args, **kwargs):
            entered.set()
            await release.wait()
            return httpx.Response(200, json={"access_token": new_at, "refresh_token": "new-rt"})

        remote = type("Remote", (), {})()
        remote.post = AsyncMock(side_effect=post)
        async with self.sessions() as first_session, self.sessions() as second_session:
            first_team = await self.make_team(first_session, access_token=token(expired=True))
            second_team = await second_session.get(Team, first_team.id)
            with patch.object(self.service.chatgpt_service, "_get_session", new=AsyncMock(return_value=remote)):
                first = asyncio.create_task(self.service.ensure_access_token(first_team, first_session, force_refresh=True))
                await asyncio.wait_for(entered.wait(), 2)
                second = asyncio.create_task(self.service.ensure_access_token(second_team, second_session, force_refresh=True))
                await asyncio.sleep(0)
                release.set()
                results = await asyncio.wait_for(asyncio.gather(first, second), 5)
            self.assertEqual(results, [new_at, new_at])
            self.assertEqual(remote.post.await_count, 1)
            await first_session.refresh(first_team)
            self.assertEqual(encryption_service.decrypt_token(first_team.refresh_token_encrypted), "new-rt")
            self.assertEqual(first_team.error_count, 0)
        await self.service.chatgpt_service.close()

    async def test_sync_cooldown_after_missing_token_preserves_team_state(self):
        cooldown = {"success": False, "temporary": True, "error_code": "upstream_cooldown", "retry_after": 30}
        async with self.sessions() as session:
            team = await self.make_team(session)
            with (
                patch.object(self.service, "ensure_access_token", new=AsyncMock(return_value=None)),
                patch.object(self.service.chatgpt_service, "get_account_cooldown", return_value=cooldown),
            ):
                result = await self.service.sync_team_info(team.id, session)
            self.assertEqual(result, cooldown)
            self.assertEqual((team.status, team.error_count), ("error", 2))

    async def test_sync_keeps_temporary_refresh_reason_after_cooldown_has_expired(self):
        limited = {"success": False, "status_code": 429, "temporary": True,
                   "retry_after": 0, "error": "上游限流"}
        async with self.sessions() as session:
            team = await self.make_team(session, access_token=token(expired=True))
            with (
                patch.object(self.service.chatgpt_service, "refresh_access_token_with_refresh_token", new=AsyncMock(return_value=limited)),
                patch.object(self.service.chatgpt_service, "get_account_cooldown", return_value=None),
            ):
                result = await self.service.sync_team_info(team.id, session)
            self.assertEqual(result, limited)
            self.assertEqual((team.status, team.error_count), ("error", 2))

    async def test_sync_refresh_temporary_failure_adds_no_further_error_after_token_expiry(self):
        cooldown = {"success": False, "temporary": True, "error_code": "upstream_cooldown", "retry_after": 45}
        async with self.sessions() as session:
            team = await self.make_team(session, access_token=token())
            ensure = AsyncMock(side_effect=[token(), None])
            with (
                patch.object(self.service, "ensure_access_token", new=ensure),
                patch.object(
                    self.service.chatgpt_service,
                    "get_account_info",
                    new=AsyncMock(return_value={"success": False, "error_code": "token_expired", "error": "token is expired"}),
                ),
                patch.object(self.service.chatgpt_service, "get_account_cooldown", return_value=cooldown),
            ):
                result = await self.service.sync_team_info(team.id, session)
            self.assertEqual(result, cooldown)
            # The first response definitively reports expiry. The later temporary
            # refresh failure must not add another failure or mark the account banned.
            self.assertEqual((team.status, team.error_count), ("expired", 3))
            self.assertEqual(ensure.await_count, 2)
            self.assertTrue(ensure.await_args_list[1].kwargs["force_refresh"])


class RedeemTemporaryOutcomeBusinessStateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pending_case = redeem_pending.RedeemPendingAttemptTests()
        await self.pending_case.asyncSetUp()

    async def asyncTearDown(self):
        await self.pending_case.asyncTearDown()

    async def assert_code_and_attempt_state(self, code, *, members, attempts):
        team, stored_attempts, records = await self.pending_case._state(code)
        async with self.pending_case.sessions() as session:
            redemption_code = await session.scalar(select(RedemptionCode).where(RedemptionCode.code == code))
        self.assertEqual(team.current_members, members)
        self.assertEqual(redemption_code.status, "unused")
        self.assertEqual(len(stored_attempts), attempts)
        self.assertEqual(records, [])
        return stored_attempts

    async def test_explicit_temporary_invite_rejection_releases_seat_and_consumes_nothing(self):
        cases = (
            ("REJECT-429", {"success": False, "temporary": True, "status_code": 429, "request_sent": True, "error": "limited"}),
            ("REJECT-NOT-SENT", {"success": False, "temporary": True, "status_code": 0, "request_sent": False, "error": "not sent"}),
        )
        for code, send_result in cases:
            with self.subTest(code=code):
                if code != cases[0][0]:
                    await self.pending_case.asyncTearDown()
                    await self.pending_case.asyncSetUp()
                await self.pending_case._seed_normal(code)
                remote = redeem_pending.PendingRemote(send_result=send_result)
                result = await self.pending_case._redeem(remote, code=code)
                self.assertFalse(result["success"])
                self.assertTrue(result["temporary"])
                self.assertEqual(len(remote.send_calls), 1)
                await self.assert_code_and_attempt_state(code, members=1, attempts=0)

    async def test_unknown_503_or_non_json_invite_keeps_reserved_seat_and_pending_attempt(self):
        cases = (
            ("UNKNOWN-503", {"success": False, "temporary": True, "status_code": 503, "request_sent": True, "outcome_unknown": True, "error": "server unavailable"}),
            ("UNKNOWN-NON-JSON", {"success": False, "temporary": True, "status_code": 200, "request_sent": True, "outcome_unknown": True, "error_code": "upstream_invalid_response", "error": "invalid json"}),
        )
        for code, send_result in cases:
            with self.subTest(code=code):
                if code != cases[0][0]:
                    await self.pending_case.asyncTearDown()
                    await self.pending_case.asyncSetUp()
                await self.pending_case._seed_normal(code)
                remote = redeem_pending.PendingRemote(send_result=send_result)
                result = await self.pending_case._redeem(remote, code=code)
                self.assertFalse(result["success"])
                self.assertIn("保留席位", result["error"])
                self.assertEqual(len(remote.send_calls), 1)
                attempts = await self.assert_code_and_attempt_state(code, members=2, attempts=1)
                self.assertEqual(attempts[0].status, "unknown")


if __name__ == "__main__":
    unittest.main()
