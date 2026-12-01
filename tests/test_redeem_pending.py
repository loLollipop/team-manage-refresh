import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models import RedemptionAttempt, RedemptionCode, RedemptionRecord, Setting, Team
from app.services.redeem_flow import RedeemFlowService
from app.services.settings import settings_service
from app.services.team import TeamService
from app.utils.time_utils import get_now


class PendingRemote:
    """Remote double whose send outcome can be unknown while the invite was accepted."""

    def __init__(self, *, send_result=None, send_exception=None, members=None, invites=None):
        self.send_result = send_result or {
            "success": True,
            "data": {"account_invites": [{"email": "user@example.com"}]},
        }
        self.send_exception = send_exception
        self.members = members if members is not None else {"success": True, "members": []}
        self.invites = invites if invites is not None else {"success": True, "items": []}
        self.send_calls = []
        self.member_calls = []
        self.invite_calls = []

    async def send_invite(self, access_token, account_id, email, db_session, identifier="default", team_id=None):
        self.send_calls.append((access_token, account_id, email, identifier, team_id))
        if self.send_exception:
            raise self.send_exception
        return self.send_result

    async def get_members(self, access_token, account_id, db_session, identifier="default", team_id=None):
        self.member_calls.append((access_token, account_id, identifier, team_id))
        return self.members

    async def get_invites(self, access_token, account_id, db_session, identifier="default", team_id=None):
        self.invite_calls.append((access_token, account_id, identifier, team_id))
        return self.invites


class BlockingRemote(PendingRemote):
    def __init__(self):
        super().__init__()
        self.started = asyncio.Event()
        self.unblock = asyncio.Event()

    async def send_invite(self, access_token, account_id, email, db_session, identifier="default", team_id=None):
        self.send_calls.append((access_token, account_id, email, identifier, team_id))
        self.started.set()
        await self.unblock.wait()
        return self.send_result


class RedeemPendingAttemptTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.temp_dir = tempfile.TemporaryDirectory()
        db_file = Path(self.temp_dir.name) / "pending.sqlite3"
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
        self.sessions = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    async def asyncTearDown(self):
        settings_service.clear_cache()
        await self.engine.dispose()
        self.temp_dir.cleanup()

    async def _seed_normal(self, code="PENDING-001"):
        async with self.sessions() as session:
            session.add_all([
                Team(
                    id=1, email="owner@example.com", access_token_encrypted="token",
                    account_id="acct-1", team_name="Pending Team", current_members=1,
                    max_members=6, status="active", pool_type="normal",
                ),
                RedemptionCode(code=code, status="unused", pool_type="normal"),
            ])
            await session.commit()

    async def _seed_virtual_welfare(self, code):
        async with self.sessions() as session:
            session.add(Team(
                id=1, email="owner@example.com", access_token_encrypted="token",
                account_id="acct-1", team_name="Pending Welfare Team", current_members=1,
                max_members=6, status="active", pool_type="welfare",
            ))
            session.add_all([
                Setting(key="welfare_common_code", value=code),
                Setting(key="welfare_common_code_team_id", value="1"),
                Setting(key="welfare_common_code_limit", value="5"),
                Setting(key="welfare_common_code_used_count", value="0"),
            ])
            await session.commit()

    @staticmethod
    def _intercept_background_task(original_create_task, coro, *args, **kwargs):
        # Do not replace asyncio's global task factory: aiosqlite needs it too.
        qualname = getattr(getattr(coro, "cr_code", None), "co_qualname", "")
        if qualname in {
            "RedeemFlowService._background_verify_sync",
            "NotificationService.check_and_notify_low_stock",
        }:
            coro.close()
            return None
        return original_create_task(coro, *args, **kwargs)

    async def _redeem(self, remote, *, email="user@example.com", code="PENDING-001", team_id=1, session=None):
        service = RedeemFlowService()
        service.chatgpt_service = remote
        original_create_task = asyncio.create_task
        owns_session = session is None
        if owns_session:
            session = self.sessions()
        try:
            with (
                patch.object(service.team_service, "ensure_access_token", new=AsyncMock(return_value="access-token")),
                patch(
                    "app.services.redeem_flow.asyncio.create_task",
                    side_effect=lambda coro, *args, **kwargs: self._intercept_background_task(
                        original_create_task, coro, *args, **kwargs
                    ),
                ),
                patch("app.services.redeem_flow.asyncio.sleep", new=AsyncMock()),
            ):
                return await service.redeem_and_join_team(email, code, team_id, session)
        finally:
            if owns_session:
                await session.close()

    async def _state(self, code):
        async with self.sessions() as session:
            team = await session.get(Team, 1)
            attempts = (await session.scalars(select(RedemptionAttempt).where(RedemptionAttempt.code == code))).all()
            records = (await session.scalars(select(RedemptionRecord).where(RedemptionRecord.code == code))).all()
            return team, attempts, records

    async def test_timeout_after_remote_acceptance_reconciles_without_second_post(self):
        code = "TIMEOUT-ACCEPTED-001"
        await self._seed_normal(code)
        remote = PendingRemote(send_exception=TimeoutError("upstream timeout"))

        first = await self._redeem(remote, code=code)
        self.assertFalse(first["success"])
        team, attempts, records = await self._state(code)
        self.assertEqual(len(remote.send_calls), 1)
        self.assertEqual(team.current_members, 2)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].status, "unknown")
        self.assertEqual(records, [])

        # The server accepted the timed-out POST.  A retry can only inspect it.
        remote.members = {"success": True, "members": [{"email": "user@example.com"}]}
        retried = await self._redeem(remote, code=code)
        self.assertTrue(retried["success"], retried)
        team, attempts, records = await self._state(code)
        self.assertEqual(len(remote.send_calls), 1)
        self.assertEqual(team.current_members, 2)
        self.assertEqual(attempts, [])
        self.assertEqual(len(records), 1)

    async def test_pending_code_blocks_a_different_email(self):
        code = "PENDING-OTHER-EMAIL-001"
        await self._seed_normal(code)
        remote = PendingRemote(send_result={"success": False, "outcome_unknown": True, "error": "timeout"})
        await self._redeem(remote, code=code)

        denied = await self._redeem(remote, email="other@example.com", code=code)
        self.assertFalse(denied["success"])
        self.assertIn("原邮箱", denied["error"])
        self.assertEqual(len(remote.send_calls), 1)
        self.assertEqual(remote.member_calls, [])
        self.assertEqual(remote.invite_calls, [])

    async def test_admin_delete_during_remote_invite_preserves_code_and_final_ledger(self):
        from app.services.redemption import RedemptionService
        code = "DELETE-INFLIGHT"
        await self._seed_normal(code)
        remote = BlockingRemote()
        task = asyncio.create_task(self._redeem(remote, code=code))
        try:
            await asyncio.wait_for(remote.started.wait(), timeout=5)
            async with self.sessions() as session:
                denied = await asyncio.wait_for(RedemptionService().delete_code(code, session), timeout=5)
                self.assertFalse(denied["success"])
        finally:
            remote.unblock.set()
            result = await asyncio.wait_for(task, timeout=10)
        self.assertTrue(result["success"], result)
        _, attempts, records = await self._state(code)
        self.assertEqual(attempts, [])
        self.assertEqual(len(records), 1)
        self.assertEqual(len(remote.send_calls), 1)

    async def test_empty_or_failed_reconciliation_keeps_pending_and_never_reposts(self):
        code = "PENDING-EMPTY-REMOTE-001"
        await self._seed_normal(code)
        remote = PendingRemote(send_result={"success": False, "outcome_unknown": True, "error": "timeout"})
        await self._redeem(remote, code=code)
        remote.members = {"success": True, "members": []}
        remote.invites = {"success": False, "error": "temporary read failure"}

        result = await self._redeem(remote, code=code)
        self.assertFalse(result["success"])
        team, attempts, records = await self._state(code)
        self.assertEqual(len(remote.send_calls), 1)
        self.assertEqual(team.current_members, 2)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(records, [])

    async def test_cancelled_send_preserves_attempt_then_later_request_can_reconcile(self):
        code = "PENDING-CANCELLED-001"
        await self._seed_normal(code)
        remote = BlockingRemote()
        task = asyncio.create_task(self._redeem(remote, code=code))
        await asyncio.wait_for(remote.started.wait(), timeout=2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        team, attempts, records = await self._state(code)
        self.assertEqual(team.current_members, 2)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].status, "unknown")
        self.assertEqual(records, [])
        remote.members = {"success": True, "members": [{"email": "user@example.com"}]}
        result = await self._redeem(remote, code=code)
        self.assertTrue(result["success"], result)
        self.assertEqual(len(remote.send_calls), 1)
        _, attempts, records = await self._state(code)
        self.assertEqual(attempts, [])
        self.assertEqual(len(records), 1)

    async def test_reservation_commit_failure_neither_changes_count_nor_calls_remote(self):
        code = "PENDING-RESERVATION-COMMIT-001"
        await self._seed_normal(code)
        remote = PendingRemote()
        async with self.sessions() as session:
            with patch.object(session, "commit", new=AsyncMock(side_effect=RuntimeError("commit unavailable"))):
                result = await self._redeem(remote, code=code, session=session)
        self.assertFalse(result["success"])
        team, attempts, records = await self._state(code)
        self.assertEqual(len(remote.send_calls), 0)
        self.assertEqual(team.current_members, 1)
        self.assertEqual(attempts, [])
        self.assertEqual(records, [])

    async def test_sync_floor_respects_pending_then_finalize_keeps_correct_count_and_record(self):
        code = "PENDING-SYNC-FLOOR-001"
        await self._seed_normal(code)
        remote = PendingRemote(send_result={"success": False, "outcome_unknown": True, "error": "timeout"})
        await self._redeem(remote, code=code)

        # Simulate a stale synchronizer in another session while the invitation is unknown.
        async with self.sessions() as sync_session:
            team = await sync_session.get(Team, 1)
            effective = await TeamService()._apply_member_count_floor(team, 1, sync_session)
            await sync_session.commit()
        self.assertEqual(effective, 2)
        self.assertEqual((await self._state(code))[0].current_members, 2)

        remote.members = {"success": True, "members": [{"email": "user@example.com"}]}
        result = await self._redeem(remote, code=code)
        self.assertTrue(result["success"], result)
        team, attempts, records = await self._state(code)
        self.assertEqual(len(remote.send_calls), 1)
        self.assertEqual(team.current_members, 2)
        self.assertEqual(attempts, [])
        self.assertEqual(len(records), 1)

    async def test_virtual_welfare_unknown_result_is_counted_once_after_reconciliation(self):
        code = "PENDING-WELFARE-001"
        await self._seed_virtual_welfare(code)
        remote = PendingRemote(send_result={"success": False, "outcome_unknown": True, "error": "timeout"})
        first = await self._redeem(remote, code=code)
        self.assertFalse(first["success"])

        remote.members = {"success": True, "members": [{"email": "user@example.com"}]}
        final = await self._redeem(remote, code=code)
        self.assertTrue(final["success"], final)
        async with self.sessions() as session:
            count = await session.scalar(select(Setting.value).where(Setting.key == "welfare_common_code_used_count"))
            records = await session.scalar(select(func.count(RedemptionRecord.id)).where(RedemptionRecord.code == code))
            attempts = await session.scalar(select(func.count(RedemptionAttempt.id)).where(RedemptionAttempt.code == code))
            team = await session.get(Team, 1)
        self.assertEqual(len(remote.send_calls), 1)
        self.assertEqual(count, "1")
        self.assertEqual(records, 1)
        self.assertEqual(attempts, 0)
        self.assertEqual(team.current_members, 2)

    async def test_later_success_does_not_hide_unknown_seat_during_member_refresh(self):
        await self._seed_normal("UNKNOWN-A")
        async with self.sessions() as session:
            team = await session.get(Team, 1)
            team.max_members = 3
            session.add(RedemptionCode(code="CONFIRMED-B", status="unused", pool_type="normal"))
            await session.commit()
        remote = PendingRemote(send_result={"success": False, "outcome_unknown": True, "error": "timeout"})
        first = await self._redeem(remote, email="a@example.com", code="UNKNOWN-A")
        self.assertFalse(first["success"])
        remote.send_result = {"success": True, "data": {"account_invites": [{"email": "b@example.com"}]}}
        second = await self._redeem(remote, email="b@example.com", code="CONFIRMED-B")
        self.assertTrue(second["success"], second)

        # A's historical snapshot was 2, but owner + B + unknown A must occupy 3.
        service = TeamService()
        service.chatgpt_service = remote
        for emails in (
            ["owner@example.com", "b@example.com"],
            ["owner@example.com", "b@example.com", " A@EXAMPLE.COM "],
        ):
            remote.members = {"success": True, "total": len(emails), "members": [{"email": e} for e in emails]}
            async with self.sessions() as session:
                with patch.object(service, "ensure_access_token", new=AsyncMock(return_value="token")):
                    result = await service.get_team_members(1, session)
                self.assertTrue(result["success"], result)
                self.assertEqual(result["total"], 3)
                team = await session.get(Team, 1)
                self.assertEqual((team.current_members, team.status), (3, "full"))
                self.assertFalse((await service.reserve_seat_if_available(1, session))["success"])
                await session.rollback()
        self.assertEqual(len(remote.send_calls), 2)

    async def test_already_member_rejection_after_sync_does_not_remove_a_real_seat(self):
        await self._seed_normal("ALREADY-MEMBER-SYNC")
        async with self.sessions() as session:
            team = await session.get(Team, 1)
            team.max_members = 3
            await session.commit()
        sessions = self.sessions

        class SyncedRejectionRemote(PendingRemote):
            async def send_invite(self, *args, **kwargs):
                self.send_calls.append((args, kwargs))
                async with sessions() as session:
                    team = await session.get(Team, 1)
                    team.last_sync = get_now()
                    await TeamService()._apply_member_count_floor(
                        team, 3, session, observed_emails={
                            "owner@example.com", "user@example.com", "b@example.com",
                        },
                    )
                    await session.commit()
                return {"success": False, "error": "already in workspace"}

        remote = SyncedRejectionRemote()
        result = await self._redeem(remote, code="ALREADY-MEMBER-SYNC")
        self.assertFalse(result["success"])
        self.assertIn("已在", result["error"])
        team, attempts, records = await self._state("ALREADY-MEMBER-SYNC")
        self.assertEqual((team.current_members, team.status), (3, "full"))
        self.assertEqual(attempts, [])
        self.assertEqual(records, [])
        self.assertEqual(len(remote.send_calls), 1)


if __name__ == "__main__":
    unittest.main()
