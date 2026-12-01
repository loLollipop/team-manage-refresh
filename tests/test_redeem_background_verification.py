"""Regression coverage for redemption's shared invite verification follow-up."""
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from app.services.redeem_flow import RedeemFlowService
from app.services.team import TeamService


class _NoopAsyncSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class RedeemBackgroundVerificationTests(unittest.IsolatedAsyncioTestCase):
    def _team_service(self) -> TeamService:
        service = TeamService()
        service._ADMIN_INVITE_VERIFY_ATTEMPTS = 3
        service._ADMIN_INVITE_VERIFY_INTERVAL_SECONDS = 0
        return service

    async def _verify(self, service: TeamService, email: str) -> None:
        # The shared verifier owns its session, but these cases only exercise
        # polling policy and must not reach an application database.
        with patch("app.database.AsyncSessionLocal", return_value=_NoopAsyncSession()):
            await service._background_verify_invite(41, email)

    async def test_rate_limit_response_never_marks_team_as_error(self):
        service = self._team_service()
        service.sync_team_info = AsyncMock(return_value={
            "success": False,
            "error": "rate limited",
            "error_code": "429",
            "status_code": 429,
            "temporary": True,
            "member_emails": [],
        })
        service._handle_api_error = AsyncMock()

        with patch("app.services.team.asyncio.sleep", new=AsyncMock()):
            await self._verify(service, "user@example.com")

        service.sync_team_info.assert_awaited_once()
        service._handle_api_error.assert_not_awaited()

    async def test_delayed_member_list_never_marks_team_as_error(self):
        service = self._team_service()
        service.sync_team_info = AsyncMock(return_value={
            "success": True,
            "member_emails": ["existing@example.com"],
        })
        service._handle_api_error = AsyncMock()

        with patch("app.services.team.asyncio.sleep", new=AsyncMock()):
            await self._verify(service, "delayed@example.com")

        self.assertEqual(service.sync_team_info.await_count, 3)
        service._handle_api_error.assert_not_awaited()

    async def test_member_discovery_stops_shared_verifier_early(self):
        service = self._team_service()
        service.sync_team_info = AsyncMock(side_effect=[
            {"success": True, "member_emails": ["existing@example.com"]},
            {"success": True, "member_emails": ["FOUND@example.com"]},
            {"success": True, "member_emails": ["should-not-be-polled@example.com"]},
        ])

        with patch("app.services.team.asyncio.sleep", new=AsyncMock()) as sleep:
            await self._verify(service, "found@example.com")

        self.assertEqual(service.sync_team_info.await_count, 2)
        self.assertEqual(sleep.await_count, 2)

    async def test_redeem_registry_reclaims_completed_task_and_delegates(self):
        service = RedeemFlowService()
        service.team_service._background_verify_invite = AsyncMock()

        await service._background_verify_sync(41, "user@example.com")
        service.team_service._background_verify_invite.assert_awaited_once_with(
            41, "user@example.com"
        )

        release = asyncio.Event()
        task = service._schedule_background_task(release.wait())
        self.assertIn(task, service._background_tasks)
        release.set()
        await task
        await asyncio.sleep(0)
        self.assertNotIn(task, service._background_tasks)
