"""Cross-flow regressions from the full project audit; no real upstream calls."""
import asyncio
import io
import unittest
import zipfile
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import Request
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models import RedemptionAttempt, RedemptionCode, RedemptionRecord, Setting, Team, TeamEmailMapping
from app.routes import admin
from app.services.redemption import RedemptionService
from app.services.settings import settings_service
from app.services.team import TeamService
from app.services.warranty import WarrantyService
from app.utils.time_utils import get_now


class AuditFixTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.execute(text("PRAGMA foreign_keys=ON"))
            await connection.run_sync(Base.metadata.create_all)
        self.service = TeamService()
        self.service.ensure_access_token = AsyncMock(return_value="synthetic")
        self.service.jwt_parser = SimpleNamespace(extract_email=lambda _: "owner@example.com", is_token_expired=lambda _: False)
        self.service.chatgpt_service = SimpleNamespace(
            get_account_info=AsyncMock(return_value={"success": True, "accounts": [{
                "account_id": "workspace", "name": "Original", "has_active_subscription": True,
                "plan_type": "team", "subscription_plan": "team", "expires_at": None,
            }]}),
            get_members=AsyncMock(return_value={"success": True, "members": [{"email": "owner@example.com", "id": "owner"}], "total": 1}),
            get_invites=AsyncMock(return_value={"success": True, "items": [], "total": 0}),
            get_account_settings=AsyncMock(return_value={"success": True, "data": {}}),
            send_invite=AsyncMock(return_value={"success": True, "data": {"account_invites": [{"email": "new@example.com"}]}}),
        )

    async def asyncTearDown(self):
        for task in self.service._background_tasks:
            task.cancel()
        await asyncio.gather(*self.service._background_tasks, return_exceptions=True)
        settings_service.clear_cache()
        await self.engine.dispose()

    async def seed_team(self, session, **values):
        data = dict(email="owner@example.com", access_token_encrypted="synthetic",
                    account_id="workspace", team_name="Original", current_members=1,
                    max_members=2, status="active", pool_type="normal")
        data.update(values)
        team = Team(**data)
        session.add(team)
        await session.commit()
        return team

    async def seed_code(self, session, team_id, code, *, days_ago=40, email="member@example.com", shared=False):
        used = get_now() - timedelta(days=days_ago)
        rc = RedemptionCode(code=code, status="used", has_warranty=not shared,
                            warranty_days=30, used_by_email=email, used_team_id=team_id,
                            used_at=used, warranty_expires_at=used + timedelta(days=30),
                            pool_type="welfare" if shared else "normal", reusable_by_seat=shared)
        session.add(rc)
        await session.commit()
        record = RedemptionRecord(code=code, email=email, team_id=team_id,
                                  account_id="workspace", redeemed_at=used)
        session.add(record)
        await session.commit()
        return rc, record

    async def test_sync_never_rebinds_or_reactivates_unsubscribed_workspace(self):
        async with self.sessions() as session:
            team = await self.seed_team(session)
            for account, active in (("other", True), ("workspace", False), ("workspace", None)):
                with self.subTest(account=account, active=active):
                    self.service.chatgpt_service.get_account_info.return_value = {"success": True, "accounts": [{
                        "account_id": account, "has_active_subscription": active,
                    }]}
                    result = await self.service.sync_team_info(team.id, session)
                    self.assertFalse(result["success"])
                    self.assertEqual(team.account_id, "workspace")
                    self.assertEqual(team.status, "expired")
                    self.service.chatgpt_service.get_members.assert_not_awaited()
            self.assertTrue((await self.service.get_team_members(team.id, session))["success"])
            self.assertEqual(team.status, "expired")

    async def test_import_deduplicates_accepted_invitation(self):
        self.service.chatgpt_service.get_invites.return_value = {"success": True, "total": 2, "items": [
            {"email_address": "owner@example.com", "status": "accepted"},
            {"email_address": "gone@example.com", "status": "revoked"},
        ]}
        async with self.sessions() as session:
            result = await self.service.import_team_single("synthetic", session, email="owner@example.com")
            self.assertTrue(result["success"], result)
            team = await session.get(Team, result["team_id"])
            self.assertEqual(team.current_members, 1)

    async def test_manual_invite_commit_failure_keeps_durable_capacity_and_blocks_retry(self):
        async with self.sessions() as session:
            team = await self.seed_team(session)
            team_id = team.id
            real_commit = session.commit
            calls = 0
            async def commit():
                nonlocal calls
                calls += 1
                # Full sync commits once, pre-send reservation once, final mapping fails.
                if calls == 3:
                    raise RuntimeError("simulated storage failure")
                await real_commit()
            with patch.object(session, "commit", side_effect=commit):
                result = await self.service.add_team_member(team_id, "new@example.com", session)
            self.assertFalse(result["success"])
        async with self.sessions() as session:
            team = await session.get(Team, team_id)
            self.assertEqual(team.current_members, 2)
            mapping = await session.scalar(select(TeamEmailMapping).where(TeamEmailMapping.email == "new@example.com"))
            self.assertEqual(mapping.source, "admin_pending")
            for _ in range(4):
                await self.service.sync_team_info(team_id, session)
            self.assertFalse((await self.service.reserve_seat_if_available(team_id, session))["success"])
            await session.rollback()
            self.assertFalse((await self.service.add_team_member(team_id, "new@example.com", session))["success"])
            self.service.chatgpt_service.send_invite.assert_awaited_once()
            removed = await self.service.remove_invite_or_member(team_id, "new@example.com", session)
            self.assertTrue(removed["success"])
            await session.refresh(team)
            self.assertEqual(team.current_members, 1)

    async def test_manual_known_rejection_releases_reserved_seat(self):
        self.service.chatgpt_service.send_invite.return_value = {"success": False, "error": "rejected", "temporary": True}
        async with self.sessions() as session:
            team = await self.seed_team(session)
            team_id = team.id
            self.assertFalse((await self.service.add_team_member(team_id, "new@example.com", session))["success"])
            await session.refresh(team)
            self.assertEqual(team.current_members, 1)
            mapping = await session.scalar(select(TeamEmailMapping).where(TeamEmailMapping.email == "new@example.com"))
            self.assertEqual(mapping.status, "removed")

    async def test_manual_unknown_and_cancelled_invites_keep_reservation(self):
        for cancelled in (False, True):
            async with self.sessions() as session:
                team = await self.seed_team(session)
                team_id = team.id
                self.service.chatgpt_service.send_invite.side_effect = asyncio.CancelledError() if cancelled else None
                self.service.chatgpt_service.send_invite.return_value = {"success": False, "outcome_unknown": True}
                if cancelled:
                    with self.assertRaises(asyncio.CancelledError):
                        await self.service.add_team_member(team_id, "new@example.com", session)
                else:
                    self.assertFalse((await self.service.add_team_member(team_id, "new@example.com", session))["success"])
                team = await session.get(Team, team_id)
                self.assertEqual(team.current_members, 2)

    async def test_old_code_cleanup_preserves_new_code_membership(self):
        async with self.sessions() as session:
            team = await self.seed_team(session)
            await self.seed_code(session, team.id, "OLD")
            await self.seed_code(session, team.id, "NEW", days_ago=1)
            warranty = WarrantyService()
            warranty.team_service.remove_invite_or_member = AsyncMock()
            result = await warranty.kick_and_destroy_expired_warranty_code(session, "OLD")
            self.assertEqual(result["category"], "destroyed", result)
            warranty.team_service.remove_invite_or_member.assert_not_awaited()
            self.assertIsNotNone(await session.scalar(select(RedemptionRecord).where(RedemptionRecord.code == "NEW")))

    async def test_withdraw_old_record_preserves_new_code_membership(self):
        async with self.sessions() as session:
            team = await self.seed_team(session)
            _, old = await self.seed_code(session, team.id, "OLD")
            await self.seed_code(session, team.id, "NEW", days_ago=1)
            with patch("app.services.team.team_service.remove_invite_or_member", new_callable=AsyncMock) as remove:
                result = await RedemptionService().withdraw_record(old.id, session)
            self.assertTrue(result["success"], result)
            remove.assert_not_awaited()

    async def test_cleanup_rechecks_renewal_while_reading_remote(self):
        async with self.sessions() as session:
            team = await self.seed_team(session)
            rc, _ = await self.seed_code(session, team.id, "OLD")
            warranty = WarrantyService()
            async def remote(team_id, email, db, *, before_remove):
                rc.extension_days = 20
                await db.commit()
                stopped = await before_remove()
                self.assertIsNotNone(stopped)
                return stopped
            warranty.team_service.remove_invite_or_member = remote
            result = await warranty.kick_and_destroy_expired_warranty_code(session, "OLD")
            self.assertEqual(result["category"], "skipped")
            self.assertIsNotNone(await session.scalar(select(RedemptionCode).where(RedemptionCode.code == "OLD")))

    async def test_shared_withdraw_preserves_other_records_and_restores_quota(self):
        async with self.sessions() as session:
            team = await self.seed_team(session, pool_type="welfare")
            rc, first = await self.seed_code(session, team.id, "SHARED", shared=True, email="a@example.com")
            session.add_all([
                RedemptionRecord(code="SHARED", email="b@example.com", team_id=team.id, account_id="workspace", redeemed_at=get_now()-timedelta(days=40)),
                Setting(key="welfare_common_code", value="SHARED"),
                Setting(key="welfare_common_code_used_count", value="2"),
            ])
            await session.commit()
            with patch("app.services.team.team_service.remove_invite_or_member", new=AsyncMock(return_value={"success": True})):
                result = await RedemptionService().withdraw_record(first.id, session)
            self.assertTrue(result["success"], result)
            await session.refresh(rc)
            self.assertIsNone(rc.used_by_email)
            self.assertIsNone(rc.used_at)
            self.assertEqual(await session.scalar(select(Setting.value).where(Setting.key == "welfare_common_code_used_count")), "1")
            self.assertEqual((await WarrantyService().scan_expired_warranty_codes(session))["codes"], [])
            self.assertEqual((await WarrantyService().kick_and_destroy_expired_warranty_code(session, "SHARED"))["category"], "skipped")
            self.assertIsNotNone(await session.scalar(select(RedemptionRecord).where(RedemptionRecord.email == "b@example.com")))

    async def test_pending_code_cannot_be_deleted_or_destroyed(self):
        async with self.sessions() as session:
            team = await self.seed_team(session)
            session.add(RedemptionCode(code="PENDING"))
            session.add(RedemptionAttempt(id="attempt", code="PENDING", email="member@example.com", team_id=team.id, pool_type="normal", minimum_members=2))
            await session.commit()
            service = RedemptionService()
            for status in ("sending", "unknown", "confirmed"):
                attempt = await session.get(RedemptionAttempt, "attempt")
                attempt.status = status
                await session.commit()
                self.assertFalse((await service.delete_code("PENDING", session))["success"])
                self.assertFalse((await service.destroy_code_with_records("PENDING", session))["success"])
            self.assertIsNotNone(await session.scalar(select(RedemptionCode).where(RedemptionCode.code == "PENDING")))
            session.add(RedemptionCode(code="UNUSED"))
            await session.commit()
            self.assertTrue((await service.delete_code("UNUSED", session))["success"])

    async def test_withdrawing_old_shared_code_does_not_reduce_rotated_code_quota(self):
        async with self.sessions() as session:
            team = await self.seed_team(session, pool_type="welfare")
            _, record = await self.seed_code(session, team.id, "OLD-SHARED", shared=True)
            session.add_all([
                Setting(key="welfare_common_code", value="NEW-SHARED"),
                Setting(key="welfare_common_code_used_count", value="3"),
            ])
            await session.commit()
            with patch("app.services.team.team_service.remove_invite_or_member", new=AsyncMock(return_value={"success": True})):
                result = await RedemptionService().withdraw_record(record.id, session)
            self.assertTrue(result["success"], result)
            self.assertEqual(await session.scalar(select(Setting.value).where(Setting.key == "welfare_common_code_used_count")), "3")

    async def test_code_cleanup_stops_when_disabled_during_remote_read(self):
        async with self.sessions() as session:
            team = await self.seed_team(session)
            await self.seed_code(session, team.id, "OLD")
            enabled = Setting(key="warranty_auto_kick_enabled", value="true")
            session.add(enabled)
            await session.commit()
            warranty = WarrantyService()
            async def remote(team_id, email, db, *, before_remove):
                enabled.value = "false"
                await db.commit()
                return await before_remove()
            warranty.team_service.remove_invite_or_member = remote
            result = await warranty.kick_and_destroy_expired_warranty_code(session, "OLD", enforce_enabled=True)
            self.assertEqual(result["skip_reason"], "disabled")
            self.assertIsNotNone(await session.scalar(select(RedemptionCode).where(RedemptionCode.code == "OLD")))

    async def test_export_preserves_filters_and_literal_codes(self):
        async with self.sessions() as session:
            session.add_all([RedemptionCode(code="=1+1", status="unused"), RedemptionCode(code="USED", used_at=get_now(), status="used")])
            await session.commit()
            response = await admin.export_codes(search=None, status_filter="unused", db=session, current_user={"is_admin": True})
            self.assertEqual(response.status_code, 200)
            with zipfile.ZipFile(io.BytesIO(response.body)) as book:
                sheet = book.read("xl/worksheets/sheet1.xml").decode()
                strings = book.read("xl/sharedStrings.xml").decode()
                self.assertNotIn("<f>", sheet)
                self.assertIn("=1+1", strings)
                self.assertNotIn(">USED<", strings)

    async def test_code_generation_matches_public_length_limit(self):
        with self.assertRaises(ValidationError):
            admin.CodeGenerateRequest(type="single", code="X"*129)
        async with self.sessions() as session:
            self.assertFalse((await RedemptionService().generate_code_single(session, code="X"*129))["success"])
            self.assertTrue((await RedemptionService().generate_code_single(session, code="X"*128))["success"])

    async def test_record_name_is_not_limited_to_latest_twenty_teams(self):
        import app.main
        async with self.sessions() as session:
            teams = [await self.seed_team(session, team_name=f"Team {i}") for i in range(21)]
            await self.seed_code(session, teams[0].id, "FIRST")
            request = Request({"type": "http", "method": "GET", "path": "/admin/records", "headers": []})
            with patch.object(admin, "build_admin_base_context", new=AsyncMock(return_value={})), patch.object(
                app.main.templates, "TemplateResponse", side_effect=lambda request, template, context: context,
            ):
                context = await admin.records_page(request, page="1", per_page=20, db=session, current_user={})
            self.assertEqual(context["records"][0]["team_name"], "Team 0")
