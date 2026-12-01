import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.database import Base
from app.main import http_exception_handler
from app.models import RedemptionCode, RedemptionRecord, Team, TeamEmailMapping
from app.routes import redeem
from app.services.redeem_flow import RedeemFlowService
from app.services.settings import settings_service


class RedeemRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.session_factory = async_sessionmaker(
            self.engine, class_=AsyncSession, expire_on_commit=False
        )
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        self.app = FastAPI()
        self.app.include_router(redeem.router)
        self.app.add_exception_handler(StarletteHTTPException, http_exception_handler)

        async def test_db():
            async with self.session_factory() as session:
                yield session

        self.app.dependency_overrides[redeem.get_db] = test_db
        self.service = RedeemFlowService()
        self.service_patch = patch.object(redeem, "redeem_flow_service", self.service)
        self.service_patch.start()
        self.addCleanup(self.service_patch.stop)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test"
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        settings_service.clear_cache()
        await self.engine.dispose()

    async def seed_codes(self):
        async with self.session_factory() as session:
            session.add_all([
                RedemptionCode(code="ROUTE-WARRANTY", status="unused", has_warranty=True, pool_type="normal"),
                RedemptionCode(code="ROUTE-NORMAL", status="unused", has_warranty=False, pool_type="normal"),
            ])
            await session.commit()

    async def assert_codes_unused(self):
        async with self.session_factory() as session:
            codes = (await session.execute(select(RedemptionCode))).scalars().all()
            self.assertEqual(len(codes), 2)
            for code in codes:
                self.assertEqual(code.status, "unused")
                self.assertIsNone(code.used_team_id)
                self.assertIsNone(code.used_by_email)
                self.assertIsNone(code.used_at)
                self.assertIsNone(code.warranty_expires_at)
            records = (await session.execute(select(RedemptionRecord))).scalars().all()
            self.assertEqual(records, [])

    async def test_confirm_empty_pool_returns_409_without_consuming_code(self):
        await self.seed_codes()
        for code in ("ROUTE-WARRANTY", "ROUTE-NORMAL"):
            with self.subTest(code=code):
                response = await self.client.post(
                    "/redeem/confirm", json={"email": "user@example.com", "code": code}
                )
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json(), {"detail": "没有可用的 Team"})
        await self.assert_codes_unused()

    async def test_confirm_all_candidates_joined_returns_409_without_consuming_code(self):
        await self.seed_codes()
        async with self.session_factory() as session:
            session.add(Team(
                id=1,
                email="owner@example.com",
                access_token_encrypted="unused-test-token",
                current_members=1,
                max_members=6,
                status="active",
                pool_type="normal",
                warranty_seat_enabled=True,
            ))
            await session.flush()
            session.add(TeamEmailMapping(team_id=1, email="user@example.com", status="joined"))
            await session.commit()

        for code in ("ROUTE-WARRANTY", "ROUTE-NORMAL"):
            with self.subTest(code=code):
                response = await self.client.post(
                    "/redeem/confirm", json={"email": "user@example.com", "code": code}
                )
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json(), {
                    "detail": "没有新的可用 Team；您已加入所有当前有席位的 Team，当前兑换码不会被消耗"
                })
        await self.assert_codes_unused()
        async with self.session_factory() as session:
            team = await session.get(Team, 1)
            self.assertEqual(team.current_members, 1)
            self.assertTrue(team.warranty_seat_enabled)

    async def test_confirm_classifies_stock_conflicts_business_errors_and_unknown_failures(self):
        for error, expected_status in [
            ("没有可用的 Team", 409),
            ("没有新的可用 Team", 409),
            ("您已加入所有可用 Team", 409),
            ("兑换码不存在", 400),
            ("兑换码已使用", 400),
            ("质保已过期", 400),
            ("unexpected storage error", 500),
        ]:
            with self.subTest(error=error):
                with patch.object(
                    self.service,
                    "redeem_and_join_team",
                    new=AsyncMock(return_value={"success": False, "error": error}),
                ):
                    response = await self.client.post(
                        "/redeem/confirm", json={"email": "user@example.com", "code": f"TEST-{error}"}
                    )
                self.assertEqual(response.status_code, expected_status)
                expected_error = redeem._UNAVAILABLE_CODE_MESSAGE if error in {
                    "兑换码不存在", "兑换码已使用"
                } else error
                self.assertEqual(response.json(), {"detail": expected_error})

    async def test_confirm_unexpected_exception_returns_500(self):
        with patch.object(
            self.service,
            "redeem_and_join_team",
            new=AsyncMock(side_effect=RuntimeError("unexpected database exception")),
        ):
            response = await self.client.post(
                "/redeem/confirm", json={"email": "user@example.com", "code": "TEST"}
            )
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {"detail": "兑换失败，请稍后重试"})
