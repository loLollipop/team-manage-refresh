import unittest
from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models import (
    RedemptionCode,
    RedemptionRecord,
    Setting,
    Team,
    TeamEmailMapping,
)
from app.services.settings import settings_service
from app.services.warranty import WarrantyService
from app.utils.time_utils import get_now


class AutomationCleanupRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.sessions = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with self.sessions() as session:
            session.add(
                Team(
                    id=7100,
                    email="owner@example.com",
                    access_token_encrypted="token",
                    account_id="acct-cleanup",
                    status="active",
                    current_members=1,
                    max_members=10,
                    pool_type="normal",
                )
            )
            await session.commit()

    async def asyncTearDown(self):
        settings_service.clear_cache()
        await self.engine.dispose()

    async def _enable_admin_cleanup(self, session, *, since, period=30):
        session.add_all(
            [
                Setting(key="auto_kick_admin_invited_enabled", value="true"),
                Setting(
                    key="auto_kick_admin_invited_enabled_since",
                    value=since.isoformat(),
                ),
                Setting(
                    key="auto_kick_admin_invited_period_days",
                    value=str(period),
                ),
            ]
        )
        await session.commit()

    async def _enable_unauthorized_cleanup(self, session, *, since):
        session.add_all(
            [
                Setting(key="auto_kick_unauthorized_enabled", value="true"),
                Setting(
                    key="auto_kick_unauthorized_enabled_since",
                    value=since.isoformat(),
                ),
            ]
        )
        await session.commit()

    @staticmethod
    def _admin_mapping(email, *, created_at, membership_started_at):
        return TeamEmailMapping(
            team_id=7100,
            email=email,
            status="invited",
            source="admin_add",
            is_admin_invited=True,
            created_at=created_at,
            membership_started_at=membership_started_at,
            last_seen_at=get_now(),
        )

    async def test_reinvite_uses_current_membership_lifecycle(self):
        now = get_now()
        async with self.sessions() as session:
            await self._enable_admin_cleanup(session, since=now - timedelta(days=120))
            session.add(
                self._admin_mapping(
                    "reinvited@example.com",
                    created_at=now - timedelta(days=100),
                    membership_started_at=now - timedelta(days=5),
                )
            )
            await session.commit()

            result = await WarrantyService().scan_admin_invited_expired_members(session)

            self.assertTrue(result["success"])
            self.assertEqual(result["candidates"], [])

    async def test_later_redemption_removes_admin_invite_candidate(self):
        now = get_now()
        async with self.sessions() as session:
            await self._enable_admin_cleanup(session, since=now - timedelta(days=120))
            session.add(
                self._admin_mapping(
                    "legal@example.com",
                    created_at=now - timedelta(days=60),
                    membership_started_at=now - timedelta(days=60),
                )
            )
            session.add(
                RedemptionCode(
                    code="LEGAL-CODE",
                    status="used",
                    used_by_email="legal@example.com",
                    used_team_id=7100,
                    used_at=now - timedelta(days=1),
                )
            )
            # Historical rows were not normalized consistently.
            session.add(
                RedemptionRecord(
                    email="  LEGAL@EXAMPLE.COM  ",
                    code="LEGAL-CODE",
                    team_id=7100,
                    account_id="acct-cleanup",
                    redeemed_at=now - timedelta(days=1),
                )
            )
            await session.commit()
            service = WarrantyService()

            scan = await service.scan_admin_invited_expired_members(session)
            item = await service.kick_admin_invited_expired_member(
                session, 7100, "legal@example.com", enforce_enabled=True
            )

            self.assertEqual(scan["candidates"], [])
            self.assertEqual(item["category"], "skipped")
            self.assertEqual(item["skip_reason"], "has_redemption_record")

    async def test_historical_redemption_email_protects_unauthorized_member(self):
        now = get_now()
        async with self.sessions() as session:
            await self._enable_unauthorized_cleanup(session, since=now - timedelta(days=2))
            session.add(
                TeamEmailMapping(
                    team_id=7100,
                    email="redeemer@example.com",
                    status="joined",
                    source="sync",
                    is_admin_invited=False,
                    created_at=now - timedelta(days=1),
                    membership_started_at=now - timedelta(days=1),
                    last_seen_at=now,
                )
            )
            session.add(
                RedemptionCode(
                    code="HISTORY-CODE",
                    status="used",
                    used_by_email="redeemer@example.com",
                    used_team_id=7100,
                    used_at=now,
                )
            )
            session.add(
                RedemptionRecord(
                    email=" REDEEMER@EXAMPLE.COM ",
                    code="HISTORY-CODE",
                    team_id=7100,
                    account_id="acct-cleanup",
                    redeemed_at=now,
                )
            )
            await session.commit()
            service = WarrantyService()

            scan = await service.scan_unauthorized_team_members(session)
            item = await service.kick_unauthorized_team_member(
                session, 7100, "redeemer@example.com", enforce_enabled=True
            )

            self.assertEqual(scan["candidates"], [])
            self.assertEqual(item["skip_reason"], "has_redemption_record")

    async def test_item_recheck_observes_disabled_switch(self):
        now = get_now()
        async with self.sessions() as session:
            await self._enable_admin_cleanup(session, since=now - timedelta(days=120))
            session.add(
                self._admin_mapping(
                    "disabled@example.com",
                    created_at=now - timedelta(days=60),
                    membership_started_at=now - timedelta(days=60),
                )
            )
            await session.commit()
            service = WarrantyService()
            scan = await service.scan_admin_invited_expired_members(session)
            self.assertEqual(scan["total"], 1)

            # Simulate another worker/admin changing the DB after the scan while
            # the scanning Session remains alive (and its caches remain stale).
            settings_service._cache["auto_kick_admin_invited_enabled"] = "true"
            async with self.sessions() as writer:
                await writer.execute(
                    update(Setting)
                    .where(Setting.key == "auto_kick_admin_invited_enabled")
                    .values(value="false")
                )
                await writer.commit()

            item = await service.kick_admin_invited_expired_member(
                session, 7100, "disabled@example.com", enforce_enabled=True
            )

            self.assertEqual(item["category"], "skipped")
            self.assertEqual(item["skip_reason"], "automation_disabled")

    async def test_unauthorized_item_recheck_observes_disabled_switch(self):
        now = get_now()
        async with self.sessions() as session:
            await self._enable_unauthorized_cleanup(session, since=now - timedelta(days=2))
            session.add(
                TeamEmailMapping(
                    team_id=7100,
                    email="unauthorized-disabled@example.com",
                    status="joined",
                    source="sync",
                    is_admin_invited=False,
                    created_at=now - timedelta(days=1),
                    membership_started_at=now - timedelta(days=1),
                    last_seen_at=now,
                )
            )
            await session.commit()
            service = WarrantyService()
            scan = await service.scan_unauthorized_team_members(session)
            self.assertEqual(scan["total"], 1)

            settings_service._cache["auto_kick_unauthorized_enabled"] = "true"
            async with self.sessions() as writer:
                await writer.execute(
                    update(Setting)
                    .where(Setting.key == "auto_kick_unauthorized_enabled")
                    .values(value="false")
                )
                await writer.commit()

            item = await service.kick_unauthorized_team_member(
                session,
                7100,
                "unauthorized-disabled@example.com",
                enforce_enabled=True,
            )

            self.assertEqual(item["category"], "skipped")
            self.assertEqual(item["skip_reason"], "automation_disabled")

    async def _check_item_recheck_after_change(self, *, extend_period):
        now = get_now()
        async with self.sessions() as session:
            await self._enable_admin_cleanup(session, since=now - timedelta(days=120))
            mapping = self._admin_mapping(
                "changed@example.com",
                created_at=now - timedelta(days=60),
                membership_started_at=now - timedelta(days=60),
            )
            session.add(mapping)
            await session.commit()
            service = WarrantyService()
            scan = await service.scan_admin_invited_expired_members(session)
            self.assertEqual(scan["total"], 1)

            async with self.sessions() as writer:
                if extend_period:
                    await writer.execute(
                        update(Setting)
                        .where(Setting.key == "auto_kick_admin_invited_period_days")
                        .values(value="90")
                    )
                else:
                    await writer.execute(
                        update(TeamEmailMapping)
                        .where(TeamEmailMapping.id == mapping.id)
                        .values(membership_started_at=now - timedelta(days=2))
                    )
                await writer.commit()

            item = await service.kick_admin_invited_expired_member(
                session, 7100, "changed@example.com", enforce_enabled=True
            )

            self.assertEqual(item["category"], "skipped")
            self.assertEqual(item["skip_reason"], "not_expired")

    async def test_item_recheck_observes_extended_period(self):
        await self._check_item_recheck_after_change(extend_period=True)

    async def test_item_recheck_observes_reinvite_despite_stale_identity_map(self):
        await self._check_item_recheck_after_change(extend_period=False)

    async def test_normal_expired_admin_invite_is_still_kicked(self):
        now = get_now()
        async with self.sessions() as session:
            await self._enable_admin_cleanup(session, since=now - timedelta(days=120))
            session.add(
                self._admin_mapping(
                    "expired@example.com",
                    created_at=now - timedelta(days=60),
                    membership_started_at=now - timedelta(days=60),
                )
            )
            await session.commit()
            service = WarrantyService()
            removed = []

            async def remove(team_id, email, db_session, *, before_remove=None):
                if before_remove:
                    guard_result = await before_remove()
                    if guard_result is not None:
                        return guard_result
                removed.append((team_id, email))
                return {"success": True, "message": "ok", "error": None}

            service.team_service.remove_invite_or_member = remove
            result = await service.run_admin_invited_member_auto_kick(session)

            self.assertEqual(result["kicked"], 1)
            self.assertEqual(removed, [(7100, "expired@example.com")])
            mapping = (
                await session.execute(
                    select(TeamEmailMapping).where(
                        TeamEmailMapping.email == "expired@example.com"
                    )
                )
            ).scalar_one()
            self.assertEqual(mapping.status, "removed")

    async def test_normal_unauthorized_member_is_still_kicked(self):
        now = get_now()
        async with self.sessions() as session:
            await self._enable_unauthorized_cleanup(session, since=now - timedelta(days=2))
            session.add(
                TeamEmailMapping(
                    team_id=7100,
                    email="unauthorized@example.com",
                    status="joined",
                    source="sync",
                    is_admin_invited=False,
                    created_at=now - timedelta(days=1),
                    membership_started_at=now - timedelta(days=1),
                    last_seen_at=now,
                )
            )
            await session.commit()
            service = WarrantyService()
            removed = []

            async def remove(team_id, email, db_session, *, before_remove=None):
                if before_remove:
                    guard_result = await before_remove()
                    if guard_result is not None:
                        return guard_result
                removed.append((team_id, email))
                return {"success": True, "message": "ok", "error": None}

            service.team_service.remove_invite_or_member = remove
            result = await service.run_unauthorized_member_auto_kick(session)

            self.assertEqual(result["kicked"], 1)
            self.assertEqual(removed, [(7100, "unauthorized@example.com")])

    async def test_delete_dispatch_rechecks_switch_after_remote_list(self):
        now = get_now()
        email = "dispatch-disabled@example.com"
        async with self.sessions() as session:
            await self._enable_unauthorized_cleanup(session, since=now - timedelta(days=2))
            session.add(
                TeamEmailMapping(
                    team_id=7100,
                    email=email,
                    status="joined",
                    source="sync",
                    is_admin_invited=False,
                    created_at=now - timedelta(days=1),
                    membership_started_at=now - timedelta(days=1),
                    last_seen_at=now,
                )
            )
            await session.commit()
            service = WarrantyService()
            delete_calls = []

            async def get_team_members(team_id, db_session):
                await db_session.execute(
                    update(Setting)
                    .where(Setting.key == "auto_kick_unauthorized_enabled")
                    .values(value="false")
                )
                await db_session.commit()
                return {
                    "success": True,
                    "members": [{"email": email, "status": "joined", "user_id": "user-race"}],
                }

            async def ensure_access_token(team, db_session):
                return "access-token"

            async def delete_member(*args, **kwargs):
                delete_calls.append((args, kwargs))
                return {"success": True, "error": None}

            service.team_service.get_team_members = get_team_members
            service.team_service.ensure_access_token = ensure_access_token
            service.team_service.chatgpt_service = SimpleNamespace(delete_member=delete_member)

            result = await service.kick_unauthorized_team_member(
                session, 7100, email, enforce_enabled=True
            )

            self.assertEqual(result["category"], "skipped")
            self.assertEqual(result["skip_reason"], "automation_disabled")
            self.assertEqual(delete_calls, [])
            mapping = (await session.execute(
                select(TeamEmailMapping)
                .where(TeamEmailMapping.email == email)
                .execution_options(populate_existing=True)
            )).scalar_one()
            self.assertEqual(mapping.status, "joined")

    async def test_revoke_dispatch_rechecks_period_after_remote_list(self):
        now = get_now()
        email = "dispatch-extended@example.com"
        async with self.sessions() as session:
            await self._enable_admin_cleanup(session, since=now - timedelta(days=120))
            session.add(
                self._admin_mapping(
                    email,
                    created_at=now - timedelta(days=60),
                    membership_started_at=now - timedelta(days=60),
                )
            )
            await session.commit()
            service = WarrantyService()
            revoke_calls = []

            async def get_team_members(team_id, db_session):
                await db_session.execute(
                    update(Setting)
                    .where(Setting.key == "auto_kick_admin_invited_period_days")
                    .values(value="90")
                )
                await db_session.commit()
                return {
                    "success": True,
                    "members": [{"email": email, "status": "invited", "user_id": None}],
                }

            async def ensure_access_token(team, db_session):
                return "access-token"

            async def delete_invite(*args, **kwargs):
                revoke_calls.append((args, kwargs))
                return {"success": True, "error": None}

            service.team_service.get_team_members = get_team_members
            service.team_service.ensure_access_token = ensure_access_token
            service.team_service.chatgpt_service = SimpleNamespace(delete_invite=delete_invite)

            result = await service.kick_admin_invited_expired_member(
                session, 7100, email, enforce_enabled=True
            )

            self.assertEqual(result["category"], "skipped")
            self.assertEqual(result["skip_reason"], "not_expired")
            self.assertEqual(revoke_calls, [])
            mapping = (await session.execute(
                select(TeamEmailMapping)
                .where(TeamEmailMapping.email == email)
                .execution_options(populate_existing=True)
            )).scalar_one()
            self.assertEqual(mapping.status, "invited")

    async def test_actual_delete_dispatch_runs_when_guard_still_allows(self):
        now = get_now()
        email = "dispatch-delete-ok@example.com"
        async with self.sessions() as session:
            await self._enable_unauthorized_cleanup(session, since=now - timedelta(days=2))
            session.add(
                TeamEmailMapping(
                    team_id=7100,
                    email=email,
                    status="joined",
                    source="sync",
                    is_admin_invited=False,
                    created_at=now - timedelta(days=1),
                    membership_started_at=now - timedelta(days=1),
                    last_seen_at=now,
                )
            )
            await session.commit()
            service = WarrantyService()
            delete_calls = []

            async def get_team_members(team_id, db_session):
                await db_session.commit()
                return {
                    "success": True,
                    "members": [{"email": email, "status": "joined", "user_id": "user-ok"}],
                }

            async def ensure_access_token(team, db_session):
                return "access-token"

            async def delete_member(*args, **kwargs):
                delete_calls.append((args, kwargs))
                return {"success": True, "error": None}

            async def sync_team_info(*args, **kwargs):
                return {"success": True}

            service.team_service.get_team_members = get_team_members
            service.team_service.ensure_access_token = ensure_access_token
            service.team_service.chatgpt_service = SimpleNamespace(delete_member=delete_member)
            service.team_service.sync_team_info = sync_team_info

            result = await service.kick_unauthorized_team_member(
                session, 7100, email, enforce_enabled=True
            )

            self.assertEqual(result["category"], "kicked")
            self.assertEqual(len(delete_calls), 1)

    async def test_actual_revoke_dispatch_runs_when_guard_still_allows(self):
        now = get_now()
        email = "dispatch-revoke-ok@example.com"
        async with self.sessions() as session:
            await self._enable_admin_cleanup(session, since=now - timedelta(days=120))
            session.add(
                self._admin_mapping(
                    email,
                    created_at=now - timedelta(days=60),
                    membership_started_at=now - timedelta(days=60),
                )
            )
            await session.commit()
            service = WarrantyService()
            revoke_calls = []

            async def get_team_members(team_id, db_session):
                await db_session.commit()
                return {
                    "success": True,
                    "members": [{"email": email, "status": "invited", "user_id": None}],
                }

            async def ensure_access_token(team, db_session):
                return "access-token"

            async def delete_invite(*args, **kwargs):
                revoke_calls.append((args, kwargs))
                return {"success": True, "error": None}

            async def sync_team_info(*args, **kwargs):
                return {"success": True}

            service.team_service.get_team_members = get_team_members
            service.team_service.ensure_access_token = ensure_access_token
            service.team_service.chatgpt_service = SimpleNamespace(delete_invite=delete_invite)
            service.team_service.sync_team_info = sync_team_info

            result = await service.kick_admin_invited_expired_member(
                session, 7100, email, enforce_enabled=True
            )

            self.assertEqual(result["category"], "kicked")
            self.assertEqual(len(revoke_calls), 1)


if __name__ == "__main__":
    unittest.main()
