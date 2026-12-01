import time
import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import jwt
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models import Team, TeamEmailMapping, RedemptionAttempt
from app.services.encryption import encryption_service
from app.services.team import TeamService
from app.utils.time_utils import get_now


def token(seconds):
    return jwt.encode(
        {"email": "owner@example.com", "exp": int(time.time()) + seconds},
        "synthetic-team-automation-test-key", algorithm="HS256",
    )


class TeamAutomationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.service = TeamService()

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def seed(self, session, **overrides):
        values = dict(
            email="owner@example.com", account_id="account", status="expired",
            access_token_encrypted=encryption_service.encrypt_token(token(-3600)),
            refresh_token_encrypted=encryption_service.encrypt_token("old-rt"),
            client_id="client", current_members=1, max_members=6,
            last_sync=get_now(),
        )
        values.update(overrides)
        team = Team(**values)
        session.add(team)
        await session.commit()
        return team

    def remote_responses(self, expires_at=None):
        return patch.multiple(
            self.service.chatgpt_service,
            refresh_access_token_with_refresh_token=AsyncMock(return_value={
                "success": True, "access_token": token(36000), "refresh_token": "new-rt",
            }),
            get_account_info=AsyncMock(return_value={"success": True, "accounts": [{
                "account_id": "account", "name": "Test", "plan_type": "team",
                "subscription_plan": "team", "expires_at": expires_at,
                "has_active_subscription": True,
            }]}),
            get_members=AsyncMock(return_value={"success": True, "total": 1, "members": [
                {"email": "owner@example.com", "id": "owner", "role": "owner"},
            ]}),
            get_invites=AsyncMock(return_value={"success": True, "items": []}),
            get_account_settings=AsyncMock(return_value={"success": True, "data": {}}),
        )

    async def test_refresh_recovers_expired_team_only_after_full_remote_sync(self):
        async with self.sessions() as session:
            team = await self.seed(session)
            with self.remote_responses():
                stats = await self.service.proactive_refresh_tokens(session)
            self.assertEqual(stats["refreshed"], 1)
            self.assertEqual(stats["recovered"], 1)
            self.assertEqual(team.status, "active")
            self.assertEqual(len((await self.service.get_available_teams(session))["teams"]), 1)

    async def test_refresh_does_not_reactivate_expired_subscription(self):
        expired = get_now() - timedelta(days=1)
        async with self.sessions() as session:
            team = await self.seed(session, expires_at=expired)
            with self.remote_responses(expired.isoformat()):
                stats = await self.service.proactive_refresh_tokens(session)
            self.assertEqual(stats["refreshed"], 1)
            self.assertEqual(stats["recovered"], 0)
            self.assertEqual(team.status, "expired")
            self.assertEqual((await self.service.get_available_teams(session))["teams"], [])

    async def test_temporary_recovery_failure_retries_with_new_at_without_rotating_again(self):
        async with self.sessions() as session:
            team = await self.seed(session)
            with self.remote_responses():
                refresh = self.service.chatgpt_service.refresh_access_token_with_refresh_token
                original_account = self.service.chatgpt_service.get_account_info
                with patch.object(self.service.chatgpt_service, "get_account_info", new=AsyncMock(
                    return_value={"success": False, "temporary": True, "status_code": 429},
                )):
                    first = await self.service.proactive_refresh_tokens(session)
                self.assertEqual((team.status, first["recovery_failed"]), ("expired", 1))
                second = await self.service.proactive_refresh_tokens(session)
                self.assertEqual(second["recovered"], 1)
                self.assertEqual(team.status, "active")
                refresh.assert_awaited_once()
                original_account.assert_awaited_once()

    async def test_member_read_does_not_postpone_due_account_sync(self):
        old_sync = get_now() - timedelta(days=8)
        async with self.sessions() as session:
            team = await self.seed(
                session, status="active", last_sync=old_sync,
                access_token_encrypted=encryption_service.encrypt_token(token(36000)),
            )
            with self.remote_responses():
                result = await self.service.get_team_members(team.id, session)
                self.service.chatgpt_service.get_account_info.assert_not_awaited()
            self.assertTrue(result["success"])
            self.assertEqual(team.last_sync, old_sync)
            with patch.object(self.service, "sync_team_info", new=AsyncMock(return_value={"success": True})) as sync:
                stats = await self.service.sync_teams_due_for_periodic_refresh(session)
            self.assertEqual(stats["due"], 1)
            sync.assert_awaited_once()

    async def test_member_read_prevents_double_release_without_delaying_full_sync(self):
        old_sync = get_now() - timedelta(days=8)
        async with self.sessions() as session:
            team = await self.seed(session, status="full", current_members=2, max_members=2, last_sync=old_sync)
            session.add(RedemptionAttempt(
                id="pending-attempt", code="CODE", email="buyer@example.com", team_id=team.id,
                pool_type="normal", minimum_members=2, created_at=get_now() - timedelta(seconds=1),
            ))
            await session.commit()
            with self.remote_responses(), patch.object(self.service, "ensure_access_token", new=AsyncMock(return_value="mock")), patch.object(
                self.service.chatgpt_service, "get_members", new=AsyncMock(return_value={
                    "success": True, "total": 2,
                    "members": [{"email": "owner@example.com"}, {"email": "buyer@example.com"}],
                }),
            ):
                members = await self.service.get_team_members(team.id, session)
            self.assertTrue(members["success"])
            self.assertEqual(team.last_sync, old_sync)
            self.assertIsNotNone(team.members_observed_at)
            await self.service.release_reserved_seat(team.id, session, operation_id="pending-attempt")
            await session.commit()
            await session.refresh(team)
            self.assertEqual((team.current_members, team.status), (2, "full"))

    async def test_recovery_rejects_missing_workspace_and_unconfirmed_subscription(self):
        async with self.sessions() as session:
            team = await self.seed(session)
            for account_id, subscription in (("another-account", True), ("account", False), ("account", None)):
                with self.subTest(account_id=account_id, subscription=subscription):
                    with self.remote_responses(), patch.object(
                        self.service.chatgpt_service, "get_account_info", new=AsyncMock(return_value={
                            "success": True, "accounts": [{
                                "account_id": account_id, "has_active_subscription": subscription,
                            }],
                        }),
                    ):
                        stats = await self.service.proactive_refresh_tokens(session)
                        self.service.chatgpt_service.get_members.assert_not_awaited()
                    self.assertEqual(team.account_id, "account")
                    self.assertEqual(team.status, "expired")
                    self.assertEqual(stats["recovered"], 0)
                    self.assertEqual((await self.service.get_available_teams(session))["teams"], [])

    async def test_reinvite_restarts_membership_but_normal_sync_preserves_it(self):
        old = get_now() - timedelta(days=40)
        async with self.sessions() as session:
            team = await self.seed(session)
            mapping = TeamEmailMapping(
                team_id=team.id, email="buyer@example.com", status="removed",
                is_admin_invited=True, created_at=old, membership_started_at=old,
            )
            session.add(mapping)
            await session.commit()
            new_start = get_now()
            await self.service.upsert_team_email_mapping(
                team.id, mapping.email, "invited", session,
                source="admin_add", is_admin_invited=True, seen_at=new_start,
            )
            await session.commit()
            self.assertEqual(mapping.created_at, old)
            self.assertEqual(mapping.membership_started_at, new_start)
            await self.service._reconcile_team_email_mappings(team.id, {mapping.email}, set(), session)
            await session.commit()
            self.assertEqual(mapping.membership_started_at, new_start)
            self.assertTrue(mapping.is_admin_invited)

    async def test_remote_rejoin_starts_new_membership_and_new_rows_get_timestamp(self):
        old = get_now() - timedelta(days=40)
        async with self.sessions() as session:
            team = await self.seed(session)
            mapping = TeamEmailMapping(
                team_id=team.id, email="buyer@example.com", status="removed", created_at=old,
            )
            session.add(mapping)
            await session.commit()
            before = get_now()
            await self.service._reconcile_team_email_mappings(
                team.id, {mapping.email}, {"new@example.com"}, session,
            )
            await session.commit()
            self.assertGreaterEqual(mapping.membership_started_at, before)
            from sqlalchemy import select
            new = await session.scalar(select(TeamEmailMapping).where(TeamEmailMapping.email == "new@example.com"))
            self.assertGreaterEqual(new.membership_started_at, before)
