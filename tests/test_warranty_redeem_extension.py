import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models import RedemptionCode, RedemptionRecord, RenewalRequest, Setting, Team
from app.services.redeem_flow import RedeemFlowService
from app.services.settings import settings_service
from app.services.warranty import WarrantyService


class RedeemExtensionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.execute(text("PRAGMA foreign_keys=ON"))
            await connection.run_sync(Base.metadata.create_all)
        self.now = datetime(2035, 3, 1, 12)

    async def asyncTearDown(self):
        settings_service.clear_cache()
        await self.engine.dispose()

    async def seed_and_redeem(self, session, mode="refresh_on_redeem"):
        first_use = self.now - timedelta(days=20)
        session.add(Team(
            id=1, email="owner@example.com", access_token_encrypted="mock",
            account_id="workspace", team_name="Team", pool_type="normal",
            current_members=2, max_members=6, status="active",
        ))
        await session.commit()
        session.add_all([
            Setting(key="warranty_expiration_mode", value=mode),
            RedemptionCode(
                code="EXTENDED", status="used", has_warranty=True,
                warranty_days=30, extension_days=10,
                used_by_email="member@example.com", used_team_id=1,
                used_at=first_use,
                warranty_expires_at=first_use + timedelta(days=40),
            ),
        ])
        await session.commit()
        session.add(RedemptionRecord(
            code="EXTENDED", email="member@example.com", team_id=1,
            account_id="workspace", redeemed_at=first_use,
            is_warranty_redemption=True,
        ))
        await session.commit()

        with patch("app.services.redeem_flow.get_now", return_value=self.now):
            result = await RedeemFlowService()._persist_confirmed_invite_once(
                db_session=session, email="member@example.com", code="EXTENDED",
                team_id=1, pool_type="normal", is_virtual_welfare_code=False,
                baseline_record_count=1, operation_id="confirmed-reuse",
            )
        self.assertTrue(result["success"])
        return await session.scalar(select(RedemptionCode).where(RedemptionCode.code == "EXTENDED"))

    async def test_renewal_after_redeem_adds_to_all_previously_approved_days(self):
        async with self.sessions() as session:
            code = await self.seed_and_redeem(session)
            before_renewal = code.warranty_expires_at
            self.assertEqual(before_renewal, self.now + timedelta(days=40))
            request = RenewalRequest(
                code=code.code, email="member@example.com", team_id=1, status="pending",
            )
            session.add(request)
            await session.commit()
            result = await WarrantyService().extend_warranty_request(session, request.id, 5)
            self.assertTrue(result["success"])
            await session.refresh(code)
            self.assertEqual(code.warranty_expires_at, before_renewal + timedelta(days=5))
            self.assertEqual(code.extension_days, 15)

    async def test_cleanup_honors_extension_after_redeem(self):
        async with self.sessions() as session:
            await self.seed_and_redeem(session)
            service = WarrantyService()
            with patch("app.services.warranty.get_now", return_value=self.now + timedelta(days=35)):
                still_valid = await service.scan_expired_warranty_codes(session)
            self.assertTrue(still_valid["success"])
            self.assertEqual(still_valid["codes"], [])
            with patch("app.services.warranty.get_now", return_value=self.now + timedelta(days=41)):
                expired = await service.scan_expired_warranty_codes(session)
            self.assertEqual([item["code"] for item in expired["codes"]], ["EXTENDED"])

    async def test_first_use_mode_keeps_original_extended_deadline(self):
        async with self.sessions() as session:
            code = await self.seed_and_redeem(session, "first_use")
            self.assertEqual(code.used_at, self.now - timedelta(days=20))
            self.assertEqual(code.warranty_expires_at, self.now + timedelta(days=20))
            self.assertEqual(code.extension_days, 10)
