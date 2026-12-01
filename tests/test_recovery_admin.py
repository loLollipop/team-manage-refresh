"""ASGI coverage for the administrator recovery endpoints.

The remote Team API is always replaced with AsyncMock objects here: recovery must
only inspect the remote state and must never send an additional invitation.
"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.middleware.sessions import SessionMiddleware

from app.database import Base
from app.dependencies.auth import require_admin
from app.models import RedemptionAttempt, RedemptionCode, RedemptionRecord, Setting, Team, TeamEmailMapping
from app.routes import recovery


class RecoveryAdminEndpointsTests(unittest.IsolatedAsyncioTestCase):
    """Each test gets an isolated file SQLite database and a real ASGI app."""

    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="recovery-admin-")
        database_path = Path(self.directory.name) / "recovery.db"
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{database_path.as_posix()}")
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        self.app = FastAPI()
        self.app.add_middleware(SessionMiddleware, secret_key="test-session-key-at-least-32-characters")
        self.app.include_router(recovery.router)

        async def test_db():
            async with self.sessions() as session:
                yield session

        async def admin_user():
            return {"username": "admin", "is_admin": True}

        self.app.dependency_overrides[recovery.get_db] = test_db
        self.admin_user = admin_user
        self.app.dependency_overrides[require_admin] = admin_user
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, raise_app_exceptions=False), base_url="http://test"
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.engine.dispose()
        self.directory.cleanup()

    async def seed(self, *, attempt_id="attempt-1", status="unknown", team_status="full"):
        """Create a reserved seat together with the ordinary code used by reconcile."""
        async with self.sessions() as session:
            team = Team(
                email="owner@example.com",
                access_token_encrypted="not-used-by-mocks",
                account_id="account-1",
                pool_type="normal",
                current_members=2,
                max_members=2,
                status=team_status,
            )
            session.add(team)
            await session.flush()
            code = f"CODE-{attempt_id}"
            session.add(RedemptionCode(code=code, pool_type="normal"))
            session.add(
                RedemptionAttempt(
                    id=attempt_id,
                    code=code,
                    email="member@example.com",
                    team_id=team.id,
                    pool_type="normal",
                    minimum_members=1,
                    status=status,
                )
            )
            await session.commit()
            return team.id, code

    async def state(self, attempt_id="attempt-1"):
        async with self.sessions() as session:
            attempt = await session.get(RedemptionAttempt, attempt_id)
            self.assertIsNotNone(attempt, "state() is only used while the reservation still exists")
            team = await session.get(Team, attempt.team_id)
            return attempt, team

    def remote_mocks(self, *, members=None, invites=None):
        """Patch all possible recovery remote access points; no network can escape."""
        return (
            patch.object(
                recovery.redeem_flow_service.team_service,
                "ensure_access_token",
                new=AsyncMock(return_value="token"),
            ),
            patch.object(
                recovery.redeem_flow_service.chatgpt_service,
                "get_members",
                new=AsyncMock(return_value=members if members is not None else {
                    "success": True, "members": [{"email": "owner@example.com"}]
                }),
            ),
            patch.object(
                recovery.redeem_flow_service.chatgpt_service,
                "get_invites",
                new=AsyncMock(return_value=invites if invites is not None else {"success": True, "items": []}),
            ),
        )

    async def test_list_requires_admin_and_includes_confirmed_unfinished_attempts(self):
        await self.seed(attempt_id="sending", status="sending")
        await self.seed(attempt_id="unknown", status="unknown")
        await self.seed(attempt_id="confirmed", status="confirmed")
        self.app.dependency_overrides.pop(require_admin)
        response = await self.client.get("/admin/redemption-attempts")
        self.assertEqual(response.status_code, 401)

        self.app.dependency_overrides[require_admin] = self.admin_user
        response = await self.client.get("/admin/redemption-attempts")
        self.assertEqual(response.status_code, 200)
        self.assertEqual({item["id"] for item in response.json()["attempts"]}, {"sending", "unknown", "confirmed"})

    async def test_reconcile_member_or_invite_confirms_locally_without_new_invite(self):
        team_id, code = await self.seed(attempt_id="member")
        member_mocks = self.remote_mocks(members={"success": True, "members": [{"email": "member@example.com"}]})
        with member_mocks[0], member_mocks[1], member_mocks[2], patch.object(
            recovery.redeem_flow_service.chatgpt_service, "send_invite", new=AsyncMock()
        ) as send_invite:
            response = await self.client.post("/admin/redemption-attempts/member/reconcile")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])
        send_invite.assert_not_awaited()
        async with self.sessions() as session:
            self.assertIsNone(await session.get(RedemptionAttempt, "member"))
            record = (await session.execute(select(RedemptionRecord).where(RedemptionRecord.code == code))).scalar_one()
            self.assertEqual((record.email, record.team_id), ("member@example.com", team_id))

        await self.seed(attempt_id="invite")
        invite_mocks = self.remote_mocks(
            members={"success": True, "members": []},
            invites={"success": True, "items": [{"email_address": "member@example.com", "status": "pending"}]},
        )
        with invite_mocks[0], invite_mocks[1], invite_mocks[2], patch.object(
            recovery.redeem_flow_service.chatgpt_service, "send_invite", new=AsyncMock()
        ) as send_invite:
            response = await self.client.post("/admin/redemption-attempts/invite/reconcile")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["success"])
        send_invite.assert_not_awaited()

    async def test_reconcile_rejects_confirmed_or_recovery_marker(self):
        await self.seed(status="confirmed")
        response = await self.client.post("/admin/redemption-attempts/attempt-1/reconcile")
        self.assertEqual(response.status_code, 409)

        await self.seed(attempt_id="marked")
        async with self.sessions() as session:
            session.add(Setting(
                key=recovery.redeem_flow_service._confirmed_invite_recovery_key(
                    "member@example.com", "CODE-marked"
                ),
                value="1",
            ))
            await session.commit()
        response = await self.client.post("/admin/redemption-attempts/marked/reconcile")
        self.assertEqual(response.status_code, 409)

    async def test_release_requires_confirmation_and_preserves_state_on_remote_errors_or_presence(self):
        await self.seed()
        response = await self.client.post("/admin/redemption-attempts/attempt-1/release", json={})
        self.assertEqual(response.status_code, 422)
        response = await self.client.post(
            "/admin/redemption-attempts/attempt-1/release", json={"confirm_no_remote_invite": False}
        )
        self.assertEqual(response.status_code, 422)

        with patch.object(
            recovery.redeem_flow_service.team_service, "ensure_access_token", new=AsyncMock(return_value="token")
        ), patch.object(
            recovery.redeem_flow_service.chatgpt_service, "get_members", new=AsyncMock(side_effect=RuntimeError("offline"))
        ):
            response = await self.client.post(
                "/admin/redemption-attempts/attempt-1/release", json={"confirm_no_remote_invite": True}
            )
        self.assertEqual(response.status_code, 502)
        attempt, team = await self.state()
        self.assertIsNotNone(attempt)
        self.assertEqual((team.current_members, team.status), (2, "full"))

        mocks = self.remote_mocks(members={"success": True, "members": [{"email": "member@example.com"}]})
        with mocks[0], mocks[1], mocks[2]:
            response = await self.client.post(
                "/admin/redemption-attempts/attempt-1/release", json={"confirm_no_remote_invite": True}
            )
        self.assertEqual(response.status_code, 409)

        mocks = self.remote_mocks(invites={"success": True, "items": [{"email_address": "member@example.com"}]})
        with mocks[0], mocks[1], mocks[2]:
            response = await self.client.post(
                "/admin/redemption-attempts/attempt-1/release", json={"confirm_no_remote_invite": True}
            )
        self.assertEqual(response.status_code, 409)

    async def test_release_rejects_confirmed_and_releases_exactly_once(self):
        await self.seed(status="confirmed")
        response = await self.client.post(
            "/admin/redemption-attempts/attempt-1/release", json={"confirm_no_remote_invite": True}
        )
        self.assertEqual(response.status_code, 409)

        await self.seed(attempt_id="releasable", status="sending")
        mocks = self.remote_mocks()
        with mocks[0], mocks[1], mocks[2]:
            response = await self.client.post(
                "/admin/redemption-attempts/releasable/release", json={"confirm_no_remote_invite": True}
            )
            again = await self.client.post(
                "/admin/redemption-attempts/releasable/release", json={"confirm_no_remote_invite": True}
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(again.status_code, 404)
        async with self.sessions() as session:
            team = (await session.execute(select(Team).where(Team.id == 2))).scalar_one()
            self.assertEqual((team.current_members, team.status), (1, "active"))

    async def test_release_never_reactivates_banned_expired_or_error_and_commit_failure_rolls_back(self):
        for status in ("banned", "expired", "error"):
            attempt_id = f"keep-{status}"
            await self.seed(attempt_id=attempt_id, team_status=status)
            mocks = self.remote_mocks()
            with mocks[0], mocks[1], mocks[2]:
                response = await self.client.post(
                    f"/admin/redemption-attempts/{attempt_id}/release", json={"confirm_no_remote_invite": True}
                )
            self.assertEqual(response.status_code, 200)
            async with self.sessions() as session:
                team = (await session.execute(
                    select(Team).where(Team.email == "owner@example.com").order_by(Team.id.desc())
                )).scalars().first()
            self.assertEqual(team.status, status)

        await self.seed(attempt_id="commit-fails")

        async def failing_commit(_session):
            raise RuntimeError("simulated commit failure")

        mocks = self.remote_mocks()
        with mocks[0], mocks[1], mocks[2], patch("app.routes.recovery.AsyncSession.commit", new=failing_commit):
            response = await self.client.post(
                "/admin/redemption-attempts/commit-fails/release", json={"confirm_no_remote_invite": True}
            )
        self.assertEqual(response.status_code, 500)
        attempt, team = await self.state("commit-fails")
        self.assertIsNotNone(attempt)
        self.assertEqual((team.current_members, team.status), (2, "full"))

    async def test_release_does_not_treat_missing_or_malformed_remote_lists_as_empty(self):
        await self.seed()
        mocks = self.remote_mocks(members={"success": True}, invites={"success": True})
        with mocks[0], mocks[1], mocks[2]:
            response = await self.client.post(
                "/admin/redemption-attempts/attempt-1/release", json={"confirm_no_remote_invite": True}
            )
        self.assertEqual(response.status_code, 502)
        attempt, team = await self.state()
        self.assertIsNotNone(attempt)
        self.assertEqual((team.current_members, team.status), (2, "full"))

    async def test_release_recounts_remote_members_instead_of_subtracting_a_snapshot(self):
        team_id, _ = await self.seed()
        async with self.sessions() as session:
            team = await session.get(Team, team_id)
            team.current_members = team.max_members = 3
            await session.commit()
        mocks = self.remote_mocks(members={"success": True, "members": [
            {"email": "owner@example.com"}, {"email": "b@example.com"}, {"email": "c@example.com"},
        ]})
        with mocks[0], mocks[1], mocks[2]:
            response = await self.client.post(
                "/admin/redemption-attempts/attempt-1/release", json={"confirm_no_remote_invite": True}
            )
        self.assertEqual(response.status_code, 200, response.text)
        async with self.sessions() as session:
            self.assertIsNone(await session.get(RedemptionAttempt, "attempt-1"))
            team = await session.get(Team, team_id)
            self.assertEqual((team.current_members, team.status), (3, "full"))
            self.assertFalse((await recovery.redeem_flow_service.team_service.reserve_seat_if_available(
                team_id, session
            ))["success"])

    async def test_release_retains_other_pending_and_mapping_without_double_counting(self):
        team_id, _ = await self.seed()
        async with self.sessions() as session:
            team = await session.get(Team, team_id)
            team.current_members = team.max_members = 4
            session.add_all([
                RedemptionAttempt(
                    id="other", code="OTHER", email="other@example.com", team_id=team_id,
                    pool_type="normal", minimum_members=4, status="unknown",
                ),
                TeamEmailMapping(team_id=team_id, email="b@example.com", status="invited"),
            ])
            await session.commit()
        mocks = self.remote_mocks(invites={"success": True, "items": [
            {"email_address": "B@EXAMPLE.COM", "status": "pending"},
        ]})
        with mocks[0], mocks[1], mocks[2]:
            response = await self.client.post(
                "/admin/redemption-attempts/attempt-1/release", json={"confirm_no_remote_invite": True}
            )
        self.assertEqual(response.status_code, 200, response.text)
        async with self.sessions() as session:
            self.assertIsNone(await session.get(RedemptionAttempt, "attempt-1"))
            self.assertIsNotNone(await session.get(RedemptionAttempt, "other"))
            team = await session.get(Team, team_id)
            self.assertEqual((team.current_members, team.status), (3, "active"))
