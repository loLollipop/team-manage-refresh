import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models import RedemptionCode, RedemptionRecord, Setting, Team, TeamEmailMapping
from app.services.redeem_flow import RedeemFlowService
from app.services.settings import settings_service


class CountingChatGPTService:
    def __init__(self, result=None):
        self.result = result or {
            "success": True,
            "data": {"account_invites": [{"email": "user@example.com"}]},
        }
        self.invite_calls = []

    async def send_invite(
        self,
        access_token,
        account_id,
        email,
        db_session,
        identifier="default",
        team_id=None,
    ):
        self.invite_calls.append((account_id, email, identifier, team_id))
        return self.result


class RedeemCommitRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.temp_dir = tempfile.TemporaryDirectory()
        database_path = Path(self.temp_dir.name) / "redeem-recovery.sqlite3"
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{database_path.as_posix()}")
        self.session_factory = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(text("PRAGMA foreign_keys=ON"))

    async def asyncTearDown(self):
        settings_service.clear_cache()
        await self.engine.dispose()
        self.temp_dir.cleanup()

    @staticmethod
    def _intercept_background_task(original_create_task, coro, *args, **kwargs):
        """Suppress only redemption's fire-and-forget work without breaking SQLAlchemy.

        ``asyncio`` is a shared module object.  Replacing ``create_task`` with a
        blanket no-op also changes the task factory seen by aiosqlite and
        SQLAlchemy while they leave async context managers, so those internals
        receive ``None`` instead of a Task.  The two application coroutines are
        identified by their coroutine code object; every other caller keeps the
        real task factory.
        """
        coroutine_code = getattr(coro, "cr_code", None)
        coroutine_qualname = getattr(coroutine_code, "co_qualname", "")
        if coroutine_qualname in {
            "RedeemFlowService._background_verify_sync",
            "NotificationService.check_and_notify_low_stock",
        }:
            coro.close()
            return None
        return original_create_task(coro, *args, **kwargs)

    async def _seed_normal(self, *, code="NORMAL-RECOVERY-001", has_warranty=False):
        async with self.session_factory() as session:
            session.add_all(
                [
                    Team(
                        id=1,
                        email="owner@example.com",
                        access_token_encrypted="encrypted-token",
                        account_id="acct-1",
                        team_name="Recovery Team",
                        current_members=1,
                        max_members=6,
                        status="active",
                        pool_type="normal",
                    ),
                    RedemptionCode(
                        code=code,
                        status="unused",
                        has_warranty=has_warranty,
                        warranty_days=30,
                        pool_type="normal",
                        reusable_by_seat=False,
                    ),
                ]
            )
            await session.commit()

    async def _redeem(
        self,
        session,
        chatgpt,
        *,
        code,
        team_id=1,
        recovery_exception=None,
    ):
        service = RedeemFlowService()
        service.chatgpt_service = chatgpt
        if recovery_exception is not None:
            service._persist_confirmed_invite_with_recovery = AsyncMock(
                side_effect=recovery_exception
            )
        original_create_task = asyncio.create_task
        with (
            patch.object(service.team_service, "ensure_access_token", new=AsyncMock(return_value="token")),
            patch(
                "app.services.redeem_flow.asyncio.create_task",
                side_effect=lambda coro, *args, **kwargs: self._intercept_background_task(
                    original_create_task, coro, *args, **kwargs
                ),
            ),
            patch("app.services.redeem_flow.asyncio.sleep", new=AsyncMock()),
        ):
            return await service.redeem_and_join_team(
                email="user@example.com",
                code=code,
                team_id=team_id,
                db_session=session,
            )

    async def _assert_committed_once(self, *, code, expected_members=2, warranty=False):
        async with self.session_factory() as session:
            team = await session.get(Team, 1)
            stored_code = (
                await session.execute(select(RedemptionCode).where(RedemptionCode.code == code))
            ).scalar_one()
            records = (
                await session.execute(select(RedemptionRecord).where(RedemptionRecord.code == code))
            ).scalars().all()
            mappings = (
                await session.execute(
                    select(TeamEmailMapping).where(
                        TeamEmailMapping.team_id == 1,
                        TeamEmailMapping.email == "user@example.com",
                    )
                )
            ).scalars().all()

            self.assertEqual(team.current_members, expected_members)
            self.assertEqual(stored_code.status, "used")
            self.assertEqual(stored_code.used_by_email, "user@example.com")
            self.assertEqual(stored_code.used_team_id, 1)
            self.assertEqual(len(records), 1)
            self.assertEqual(len(mappings), 1)
            self.assertEqual(records[0].is_warranty_redemption, warranty)
            if warranty:
                self.assertIsNotNone(stored_code.warranty_expires_at)

    async def _seed_virtual_welfare(self, *, code, used_count="0"):
        async with self.session_factory() as session:
            session.add(
                Team(
                    id=1,
                    email="welfare-owner@example.com",
                    access_token_encrypted="encrypted-token",
                    account_id="acct-1",
                    team_name="Welfare Recovery Team",
                    current_members=1,
                    max_members=6,
                    status="active",
                    pool_type="welfare",
                )
            )
            session.add_all(
                [
                    Setting(key="welfare_common_code", value=code),
                    Setting(key="welfare_common_code_team_id", value="1"),
                    Setting(key="welfare_common_code_limit", value="5"),
                    Setting(key="welfare_common_code_used_count", value=used_count),
                ]
            )
            await session.commit()

    async def test_final_commit_failure_recovers_without_second_invite_or_seat(self):
        code = "NORMAL-RECOVERY-001"
        await self._seed_normal(code=code)
        chatgpt = CountingChatGPTService()

        async with self.session_factory() as session:
            real_commit = session.commit
            commit_calls = 0

            async def fail_second_commit_before_write():
                nonlocal commit_calls
                commit_calls += 1
                if commit_calls == 2:
                    raise RuntimeError("injected final commit failure")
                return await real_commit()

            with patch.object(session, "commit", new=fail_second_commit_before_write):
                result = await self._redeem(session, chatgpt, code=code)

        self.assertTrue(result["success"], result.get("error"))
        self.assertEqual(len(chatgpt.invite_calls), 1)
        await self._assert_committed_once(code=code)

    async def test_commit_succeeds_then_raises_is_recognized_as_committed(self):
        code = "AFTER-COMMIT-001"
        await self._seed_normal(code=code)
        chatgpt = CountingChatGPTService()

        async with self.session_factory() as session:
            real_commit = session.commit
            commit_calls = 0

            async def fail_after_second_commit():
                nonlocal commit_calls
                commit_calls += 1
                result = await real_commit()
                if commit_calls == 2:
                    raise RuntimeError("injected post-commit transport failure")
                return result

            with patch.object(session, "commit", new=fail_after_second_commit):
                result = await self._redeem(session, chatgpt, code=code)

        self.assertTrue(result["success"], result.get("error"))
        self.assertEqual(len(chatgpt.invite_calls), 1)
        await self._assert_committed_once(code=code)

    async def test_warranty_final_commit_recovery_does_not_double_apply(self):
        code = "WARRANTY-RECOVERY-001"
        await self._seed_normal(code=code, has_warranty=True)
        chatgpt = CountingChatGPTService()

        async with self.session_factory() as session:
            real_commit = session.commit
            commit_calls = 0

            async def fail_second_commit_before_write():
                nonlocal commit_calls
                commit_calls += 1
                if commit_calls == 2:
                    raise RuntimeError("injected warranty commit failure")
                return await real_commit()

            with patch.object(session, "commit", new=fail_second_commit_before_write):
                result = await self._redeem(session, chatgpt, code=code)

        self.assertTrue(result["success"], result.get("error"))
        self.assertEqual(len(chatgpt.invite_calls), 1)
        await self._assert_committed_once(code=code, warranty=True)

    async def test_permanent_finalize_failure_keeps_confirmed_seat_and_never_reinvites(self):
        code = "PERMANENT-FAIL-001"
        await self._seed_normal(code=code)
        chatgpt = CountingChatGPTService()
        async with self.engine.begin() as connection:
            await connection.execute(
                text(
                    """
                    CREATE TRIGGER reject_redemption_record
                    BEFORE INSERT ON redemption_records
                    BEGIN
                        SELECT RAISE(FAIL, 'permanent redemption record failure');
                    END
                    """
                )
            )

        async with self.session_factory() as session:
            result = await self._redeem(session, chatgpt, code=code)

        self.assertFalse(result["success"])
        self.assertIn("邀请已确认发送", result["error"])
        self.assertIn("请勿重复兑换", result["error"])
        self.assertEqual(len(chatgpt.invite_calls), 1)
        async with self.session_factory() as session:
            team = await session.get(Team, 1)
            stored_code = (
                await session.execute(select(RedemptionCode).where(RedemptionCode.code == code))
            ).scalar_one()
            record_count = (
                await session.execute(
                    select(func.count(RedemptionRecord.id)).where(RedemptionRecord.code == code)
                )
            ).scalar_one()
            mapping = (
                await session.execute(
                    select(TeamEmailMapping).where(
                        TeamEmailMapping.team_id == 1,
                        TeamEmailMapping.email == "user@example.com",
                    )
                )
            ).scalar_one()
            self.assertEqual(team.current_members, 2)
            self.assertEqual(stored_code.status, "used")
            self.assertEqual(stored_code.used_by_email, "user@example.com")
            self.assertEqual(stored_code.used_team_id, 1)
            self.assertEqual(record_count, 0)
            self.assertEqual(mapping.status, "invited")

    async def test_recovery_helper_exception_keeps_confirmed_seat_without_reinvite(self):
        code = "RECOVERY-HELPER-FAIL-001"
        await self._seed_normal(code=code)
        chatgpt = CountingChatGPTService()

        async with self.session_factory() as session:
            result = await self._redeem(
                session,
                chatgpt,
                code=code,
                recovery_exception=RuntimeError("injected recovery helper failure"),
            )

        self.assertFalse(result["success"])
        self.assertIn("邀请已确认发送", result["error"])
        self.assertIn("请勿重复兑换", result["error"])
        self.assertEqual(len(chatgpt.invite_calls), 1)
        async with self.session_factory() as session:
            team = await session.get(Team, 1)
            self.assertEqual(team.current_members, 2)

    async def test_virtual_welfare_counter_is_incremented_once_during_recovery(self):
        code = "WELFARE-RECOVERY-001"
        await self._seed_virtual_welfare(code=code)

        chatgpt = CountingChatGPTService()
        async with self.session_factory() as session:
            real_commit = session.commit
            commit_calls = 0

            async def fail_second_commit_before_write():
                nonlocal commit_calls
                commit_calls += 1
                if commit_calls == 2:
                    raise RuntimeError("injected welfare commit failure")
                return await real_commit()

            with patch.object(session, "commit", new=fail_second_commit_before_write):
                result = await self._redeem(session, chatgpt, code=code)

        self.assertTrue(result["success"], result.get("error"))
        self.assertEqual(len(chatgpt.invite_calls), 1)
        async with self.session_factory() as session:
            team = await session.get(Team, 1)
            counter = (
                await session.execute(
                    select(Setting).where(Setting.key == "welfare_common_code_used_count")
                )
            ).scalar_one()
            record_count = (
                await session.execute(
                    select(func.count(RedemptionRecord.id)).where(RedemptionRecord.code == code)
                )
            ).scalar_one()
            self.assertEqual(team.current_members, 2)
            self.assertEqual(counter.value, "1")
            self.assertEqual(record_count, 1)

    async def test_virtual_welfare_post_commit_exception_does_not_double_count(self):
        code = "WELFARE-AFTER-COMMIT-001"
        await self._seed_virtual_welfare(code=code)
        chatgpt = CountingChatGPTService()

        async with self.session_factory() as session:
            real_commit = session.commit
            commit_calls = 0

            async def fail_after_second_commit():
                nonlocal commit_calls
                commit_calls += 1
                result = await real_commit()
                if commit_calls == 2:
                    raise RuntimeError("injected welfare post-commit failure")
                return result

            with patch.object(session, "commit", new=fail_after_second_commit):
                result = await self._redeem(session, chatgpt, code=code)

        self.assertTrue(result["success"], result.get("error"))
        self.assertEqual(len(chatgpt.invite_calls), 1)
        async with self.session_factory() as session:
            counter = (
                await session.execute(
                    select(Setting).where(Setting.key == "welfare_common_code_used_count")
                )
            ).scalar_one()
            record_count = (
                await session.execute(
                    select(func.count(RedemptionRecord.id)).where(RedemptionRecord.code == code)
                )
            ).scalar_one()
            self.assertEqual(counter.value, "1")
            self.assertEqual(record_count, 1)

    async def test_virtual_welfare_permanent_record_failure_compensates_counter_once(self):
        code = "WELFARE-PERMANENT-FAIL-001"
        await self._seed_virtual_welfare(code=code)
        chatgpt = CountingChatGPTService()
        async with self.engine.begin() as connection:
            await connection.execute(
                text(
                    """
                    CREATE TRIGGER reject_redemption_record
                    BEFORE INSERT ON redemption_records
                    BEGIN
                        SELECT RAISE(FAIL, 'permanent redemption record failure');
                    END
                    """
                )
            )

        async with self.session_factory() as session:
            result = await self._redeem(session, chatgpt, code=code)

        self.assertFalse(result["success"])
        self.assertIn("邀请已确认发送", result["error"])
        self.assertIn("请勿重复兑换", result["error"])
        # 新请求、新服务实例且让系统选 Team，仍必须识别此前未核对的成功邀请。
        async with self.session_factory() as session:
            retried = await self._redeem(session, chatgpt, code=code, team_id=None)
        self.assertFalse(retried["success"])
        self.assertIn("人工核对", retried["error"])
        self.assertEqual(len(chatgpt.invite_calls), 1)
        async with self.session_factory() as session:
            team = await session.get(Team, 1)
            counter = (
                await session.execute(
                    select(Setting).where(Setting.key == "welfare_common_code_used_count")
                )
            ).scalar_one()
            record_count = (
                await session.execute(
                    select(func.count(RedemptionRecord.id)).where(RedemptionRecord.code == code)
                )
            ).scalar_one()
            recovery_markers = (
                await session.execute(
                    select(Setting).where(Setting.key.like("redemption_recovery_%"))
                )
            ).scalars().all()
            self.assertEqual(team.current_members, 2)
            self.assertEqual(counter.value, "1")
            self.assertEqual(record_count, 0)
            self.assertEqual(len(recovery_markers), 1)

    async def test_reusable_code_pending_recovery_blocks_automatic_team_retry(self):
        code = "REUSABLE-PENDING-001"
        await self._seed_normal(code=code)
        async with self.session_factory() as session:
            stored_code = await session.scalar(select(RedemptionCode).where(RedemptionCode.code == code))
            stored_code.reusable_by_seat = True
            session.add(Team(
                id=2, email="owner2@example.com", access_token_encrypted="encrypted-token",
                account_id="acct-2", team_name="Another Team", current_members=1,
                max_members=6, status="active", pool_type="normal",
            ))
            await session.commit()
        async with self.engine.begin() as connection:
            await connection.execute(text("""
                CREATE TRIGGER reject_redemption_record BEFORE INSERT ON redemption_records
                BEGIN SELECT RAISE(FAIL, 'permanent redemption record failure'); END
            """))

        chatgpt = CountingChatGPTService()
        async with self.session_factory() as session:
            first = await self._redeem(session, chatgpt, code=code)
        self.assertFalse(first["success"])
        self.assertIn("邀请已确认发送", first["error"])
        async with self.session_factory() as session:
            retried = await self._redeem(session, chatgpt, code=code, team_id=None)
        self.assertFalse(retried["success"])
        self.assertIn("人工核对", retried["error"])
        self.assertEqual(len(chatgpt.invite_calls), 1)
        async with self.session_factory() as session:
            self.assertEqual((await session.get(Team, 1)).current_members, 2)
            self.assertEqual((await session.get(Team, 2)).current_members, 1)

    async def test_remote_invite_failure_still_rolls_back_reservation(self):
        code = "REMOTE-FAIL-001"
        await self._seed_normal(code=code)
        chatgpt = CountingChatGPTService(
            {"success": False, "error": "temporary upstream failure", "error_code": "upstream"}
        )

        async with self.session_factory() as session:
            result = await self._redeem(session, chatgpt, code=code)

        self.assertFalse(result["success"])
        async with self.session_factory() as session:
            team = await session.get(Team, 1)
            stored_code = (
                await session.execute(select(RedemptionCode).where(RedemptionCode.code == code))
            ).scalar_one()
            record_count = (
                await session.execute(
                    select(func.count(RedemptionRecord.id)).where(RedemptionRecord.code == code)
                )
            ).scalar_one()
            self.assertEqual(team.current_members, 1)
            self.assertEqual(stored_code.status, "unused")
            self.assertEqual(record_count, 0)


if __name__ == "__main__":
    unittest.main()
