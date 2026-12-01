import unittest
from unittest.mock import patch

from fastapi import FastAPI
from httpx import AsyncClient, ASGITransport

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request

from app.database import Base, get_db
from app.models import RedemptionCode, RedemptionRecord, Team
from app.routes.warranty import _client_ip, router
from app.services.warranty import warranty_service
from app.services.settings import settings_service
from app.services.warranty import WarrantyService, _query_rate_limit
from app.utils.time_utils import get_now


class _SyncStub:
    @staticmethod
    def _normalize_member_email(email):
        return str(email or "").strip().lower()

    async def sync_team_info(self, team_id, db_session):
        return {"success": True, "member_emails": ["owner@example.com"], "error": None}


class WarrantySecurityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings_service.clear_cache()
        _query_rate_limit.clear()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.session_factory = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    async def asyncTearDown(self):
        settings_service.clear_cache()
        _query_rate_limit.clear()
        await self.engine.dispose()

    async def _seed_used_code(self, session, code="PRIVATE-CODE-001"):
        team = Team(
            id=801,
            email="team-owner@example.com",
            access_token_encrypted="token",
            account_id="acct-801",
            team_name="Private Team",
            current_members=2,
            max_members=6,
            status="active",
            pool_type="normal",
        )
        redemption_code = RedemptionCode(
            code=code,
            status="used",
            has_warranty=True,
            warranty_days=30,
            used_by_email="owner@example.com",
            used_team_id=801,
            used_at=get_now(),
        )
        record = RedemptionRecord(
            email="owner@example.com",
            code=code,
            team_id=801,
            account_id="acct-801",
        )
        session.add_all([team, redemption_code, record])
        await session.commit()

    async def test_wrong_email_does_not_leak_code_or_owner_record(self):
        async with self.session_factory() as session:
            await self._seed_used_code(session)
            service = WarrantyService()
            service.team_service = _SyncStub()

            result = await service.check_warranty_status(
                session,
                email="attacker@example.com",
                code="PRIVATE-CODE-001",
            )

            self.assertTrue(result["success"])
            self.assertEqual(result["records"], [])
            self.assertIsNone(result["original_code"])
            self.assertFalse(result["has_warranty"])
            self.assertFalse(result["can_reuse"])
            self.assertNotIn("owner@example.com", str(result))
            self.assertNotIn("Private Team", str(result))

    async def test_matching_pair_returns_only_that_pair(self):
        async with self.session_factory() as session:
            await self._seed_used_code(session, code="PRIVATE-CODE-OWNER")
            service = WarrantyService()
            service.team_service = _SyncStub()

            result = await service.check_warranty_status(
                session,
                email="OWNER@example.com",
                code="PRIVATE-CODE-OWNER",
            )

            self.assertTrue(result["success"])
            self.assertEqual(len(result["records"]), 1)
            self.assertEqual(result["records"][0]["email"], "owner@example.com")
            self.assertEqual(result["records"][0]["code"], "PRIVATE-CODE-OWNER")

    async def test_used_code_without_history_does_not_leak_code_details(self):
        async with self.session_factory() as session:
            session.add(
                RedemptionCode(
                    code="ORPHAN-USED-001",
                    status="used",
                    has_warranty=True,
                    warranty_days=30,
                )
            )
            await session.commit()
            service = WarrantyService()
            service.team_service = _SyncStub()

            result = await service.check_warranty_status(
                session,
                email="prospective@example.com",
                code="ORPHAN-USED-001",
            )

            self.assertTrue(result["success"])
            self.assertEqual(result["records"], [])
            self.assertIsNone(result["original_code"])
            self.assertFalse(result["has_warranty"])
            self.assertFalse(result["warranty_valid"])
            self.assertIsNone(result["warranty_expires_at"])
            self.assertNotIn("ORPHAN-USED-001", str(result))

    async def test_unused_code_with_ownership_fields_does_not_leak_code_details(self):
        async with self.session_factory() as session:
            session.add_all([
                RedemptionCode(
                    code="ORPHAN-OWNER-EMAIL-001",
                    status="unused",
                    has_warranty=True,
                    warranty_days=30,
                    used_by_email="stale-secret@example.com",
                ),
                RedemptionCode(
                    code="ORPHAN-OWNER-TEAM-001",
                    status="unused",
                    has_warranty=True,
                    warranty_days=30,
                    used_team_id=999,
                ),
                RedemptionCode(
                    code="ORPHAN-OWNER-TIME-001",
                    status="unused",
                    has_warranty=True,
                    warranty_days=30,
                    used_at=get_now(),
                ),
            ])
            await session.commit()
            service = WarrantyService()
            service.team_service = _SyncStub()

            for code in (
                "ORPHAN-OWNER-EMAIL-001",
                "ORPHAN-OWNER-TEAM-001",
                "ORPHAN-OWNER-TIME-001",
            ):
                with self.subTest(code=code):
                    result = await service.check_warranty_status(
                        session,
                        email="prospective@example.com",
                        code=code,
                    )

                    self.assertTrue(result["success"])
                    self.assertEqual(result["records"], [])
                    self.assertIsNone(result["original_code"])
                    self.assertFalse(result["has_warranty"])
                    self.assertFalse(result["warranty_valid"])
                    self.assertIsNone(result["warranty_expires_at"])
                    self.assertNotIn(code, str(result))
                    self.assertNotIn("stale-secret@example.com", str(result))

    async def test_pristine_unused_code_returns_unused_details(self):
        async with self.session_factory() as session:
            session.add(
                RedemptionCode(
                    code="PRISTINE-UNUSED-001",
                    status="unused",
                    has_warranty=True,
                    warranty_days=30,
                )
            )
            await session.commit()
            service = WarrantyService()
            service.team_service = _SyncStub()

            result = await service.check_warranty_status(
                session,
                email="prospective@example.com",
                code="PRISTINE-UNUSED-001",
            )

            self.assertTrue(result["success"])
            self.assertEqual(len(result["records"]), 1)
            self.assertEqual(result["original_code"], "PRISTINE-UNUSED-001")
            self.assertEqual(result["records"][0]["status"], "unused")
            self.assertFalse(result["can_reuse"])

    async def test_service_requires_email_and_code(self):
        async with self.session_factory() as session:
            service = WarrantyService()
            result = await service.check_warranty_status(session, email="owner@example.com")
            self.assertFalse(result["success"])
            self.assertIn("同时提供", result["error"])

    async def test_anonymous_route_requires_pair_and_filters_shared_code_records(self):
        async with self.session_factory() as session:
            await self._seed_used_code(session)
            session.add(RedemptionRecord(
                email="another@example.com", code="PRIVATE-CODE-001", team_id=801, account_id="acct-801",
            ))
            await session.commit()
        app = FastAPI()
        app.include_router(router)
        async def database():
            async with self.session_factory() as session:
                yield session
        app.dependency_overrides[get_db] = database
        with patch.object(warranty_service, "team_service", _SyncStub()):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://local") as client:
                missing = await client.post("/warranty/check", json={"email": "owner@example.com"})
                self.assertEqual(missing.status_code, 400)
                wrong = await client.post("/warranty/check", json={"email": "wrong@example.com", "code": "PRIVATE-CODE-001"})
                self.assertEqual(wrong.status_code, 200)
                self.assertEqual(wrong.json()["records"], [])
                matched = await client.post("/warranty/check", json={"email": "owner@example.com", "code": "PRIVATE-CODE-001"})
                self.assertEqual(matched.status_code, 200, matched.text)
                self.assertEqual(len(matched.json()["records"]), 1)
                self.assertNotIn("another@example.com", matched.text)

    async def test_route_limit_cannot_be_bypassed_with_forwarded_headers(self):
        app = FastAPI()
        app.include_router(router)
        async def database():
            async with self.session_factory() as session:
                yield session
        app.dependency_overrides[get_db] = database
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://local") as client:
            for index in range(31):
                response = await client.post("/warranty/check", json={
                    "email": f"person{index}@example.com", "code": f"missing-{index}",
                }, headers={"X-Forwarded-For": f"198.51.100.{index}", "X-Real-IP": f"203.0.113.{index}"})
                self.assertEqual(response.status_code, 200 if index < 30 else 429)

    def test_client_ip_ignores_untrusted_forwarding_headers(self):
        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/warranty/check",
                "headers": [
                    (b"x-forwarded-for", b"203.0.113.9"),
                    (b"x-real-ip", b"198.51.100.7"),
                ],
                "client": ("10.0.0.8", 43210),
            }
        )
        self.assertEqual(_client_ip(request), "10.0.0.8")


if __name__ == "__main__":
    unittest.main()
