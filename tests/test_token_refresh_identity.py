import time
import unittest
from unittest.mock import AsyncMock, patch

import jwt
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.models import Team
from app.services.encryption import encryption_service
from app.services.team import TeamService


def make_token(email=None, *, expired=False, serial="1"):
    payload = {"exp": int(time.time()) + (-3600 if expired else 3600), "jti": serial}
    if email is not None:
        payload["email"] = email
    return jwt.encode(payload, "synthetic-refresh-identity-test-key", algorithm="HS256")


class TokenRefreshIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.service = TeamService()

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def create_team(self, *, access_token, refresh_token=None, session_token=None, id_token=None):
        team = Team(
            email=" Owner@Example.com ", account_id="account",
            access_token_encrypted=encryption_service.encrypt_token(access_token),
            refresh_token_encrypted=(encryption_service.encrypt_token(refresh_token) if refresh_token else None),
            session_token_encrypted=(encryption_service.encrypt_token(session_token) if session_token else None),
            id_token_encrypted=(encryption_service.encrypt_token(id_token) if id_token else None),
            client_id="client", status="error", error_count=2,
        )
        return team

    async def test_rt_different_email_is_rejected_and_valid_original_token_is_returned(self):
        original = make_token("owner@example.com", serial="original")
        other = make_token("other@example.com", serial="other")
        async with self.sessions() as session:
            team = await self.create_team(access_token=original, refresh_token="old-rt")
            session.add(team)
            await session.commit()
            old_credentials = (team.access_token_encrypted, team.refresh_token_encrypted, team.id_token_encrypted)
            with patch.object(self.service.chatgpt_service, "refresh_access_token_with_refresh_token",
                              new=AsyncMock(return_value={"success": True, "access_token": other,
                                                          "refresh_token": "rotated-rt"})):
                self.assertEqual(await self.service.ensure_access_token(team, session, force_refresh=True), original)
            self.assertEqual((team.access_token_encrypted, team.refresh_token_encrypted, team.id_token_encrypted), old_credentials)
            self.assertEqual((team.status, team.error_count), ("error", 2))

    async def test_st_different_email_is_rejected_without_overwriting_credentials(self):
        original = make_token("owner@example.com", expired=True)
        other = make_token("other@example.com", serial="other")
        async with self.sessions() as session:
            team = await self.create_team(access_token=original, session_token="old-st")
            session.add(team)
            await session.commit()
            old_credentials = (team.access_token_encrypted, team.session_token_encrypted, team.id_token_encrypted)
            with patch.object(self.service.chatgpt_service, "refresh_access_token_with_session_token",
                              new=AsyncMock(return_value={"success": True, "access_token": other,
                                                          "session_token": "rotated-st"})):
                self.assertIsNone(await self.service.ensure_access_token(team, session, force_refresh=True))
            self.assertEqual((team.access_token_encrypted, team.session_token_encrypted, team.id_token_encrypted), old_credentials)
            self.assertEqual(team.error_count, 3)

    async def test_conflicting_id_token_identity_is_rejected(self):
        original = make_token("owner@example.com", serial="original")
        matching_at = make_token("owner@example.com", serial="new-at")
        conflicting_id = make_token("other@example.com", serial="new-id")
        async with self.sessions() as session:
            team = await self.create_team(access_token=original, refresh_token="old-rt")
            session.add(team)
            await session.commit()
            old_credentials = (team.access_token_encrypted, team.refresh_token_encrypted, team.id_token_encrypted)
            with patch.object(self.service.chatgpt_service, "refresh_access_token_with_refresh_token",
                              new=AsyncMock(return_value={"success": True, "access_token": matching_at,
                                                          "id_token": conflicting_id, "refresh_token": "new-rt"})):
                self.assertEqual(await self.service.ensure_access_token(team, session, force_refresh=True), original)
            self.assertEqual((team.access_token_encrypted, team.refresh_token_encrypted, team.id_token_encrypted), old_credentials)

    async def test_same_email_case_and_whitespace_is_accepted(self):
        original = make_token("owner@example.com", expired=True)
        refreshed = make_token("OWNER@EXAMPLE.COM", serial="refreshed")
        async with self.sessions() as session:
            team = await self.create_team(access_token=original, refresh_token="old-rt")
            session.add(team)
            await session.commit()
            with patch.object(self.service.chatgpt_service, "refresh_access_token_with_refresh_token",
                              new=AsyncMock(return_value={"success": True, "access_token": refreshed,
                                                          "refresh_token": "new-rt"})):
                self.assertEqual(await self.service.ensure_access_token(team, session, force_refresh=True), refreshed)
            self.assertEqual(encryption_service.decrypt_token(team.access_token_encrypted), refreshed)
            self.assertEqual(encryption_service.decrypt_token(team.refresh_token_encrypted), "new-rt")
            self.assertEqual((team.status, team.error_count), ("active", 0))

    async def test_rejected_rt_candidate_can_use_matching_st_candidate(self):
        original = make_token("owner@example.com", expired=True)
        wrong = make_token("other@example.com", serial="wrong")
        accepted = make_token("owner@example.com", serial="accepted")
        async with self.sessions() as session:
            team = await self.create_team(access_token=original, refresh_token="old-rt", session_token="old-st")
            session.add(team)
            await session.commit()
            with patch.object(self.service.chatgpt_service, "refresh_access_token_with_refresh_token",
                              new=AsyncMock(return_value={"success": True, "access_token": wrong,
                                                          "refresh_token": "bad-rotated-rt"})), \
                 patch.object(self.service.chatgpt_service, "refresh_access_token_with_session_token",
                              new=AsyncMock(return_value={"success": True, "access_token": accepted,
                                                          "session_token": "new-st"})):
                self.assertEqual(await self.service.ensure_access_token(team, session, force_refresh=True), accepted)
            self.assertEqual(encryption_service.decrypt_token(team.access_token_encrypted), accepted)
            self.assertEqual(encryption_service.decrypt_token(team.refresh_token_encrypted), "old-rt")
            self.assertEqual(encryption_service.decrypt_token(team.session_token_encrypted), "new-st")

    async def test_email_less_at_is_accepted_only_when_id_token_confirms_identity(self):
        original = make_token("owner@example.com", expired=True)
        at_without_email = make_token(None, serial="at-without-email")
        matching_id = make_token("owner@example.com", serial="matching-id")
        async with self.sessions() as session:
            team = await self.create_team(access_token=original, refresh_token="old-rt")
            session.add(team)
            await session.commit()
            with patch.object(self.service.chatgpt_service, "refresh_access_token_with_refresh_token",
                              new=AsyncMock(return_value={"success": True, "access_token": at_without_email,
                                                          "id_token": matching_id})):
                self.assertEqual(await self.service.ensure_access_token(team, session, force_refresh=True), at_without_email)
            self.assertEqual(encryption_service.decrypt_token(team.id_token_encrypted), matching_id)

    async def test_missing_malformed_expired_or_unidentified_at_never_overwrites_tokens(self):
        for source in ("refresh", "session"):
            for invalid in (None, "not-a-jwt", make_token("owner@example.com", expired=True), make_token(None)):
                with self.subTest(source=source, token_kind=str(invalid)[:12]):
                    original = make_token("owner@example.com", serial="original")
                    async with self.sessions() as session:
                        team = await self.create_team(
                            access_token=original,
                            refresh_token="original-rt" if source == "refresh" else None,
                            session_token="original-st" if source == "session" else None,
                        )
                        session.add(team)
                        await session.commit()
                        team_id = team.id
                        ciphertexts = (team.access_token_encrypted, team.refresh_token_encrypted, team.session_token_encrypted)
                        method = f"refresh_access_token_with_{source}_token"
                        with patch.object(self.service.chatgpt_service, method, new=AsyncMock(return_value={
                            "success": True, "access_token": invalid,
                            "refresh_token": "untrusted-rt", "session_token": "untrusted-st",
                        })):
                            self.assertEqual(await self.service.ensure_access_token(team, session, force_refresh=True), original)
                    async with self.sessions() as session:
                        stored = await session.get(Team, team_id)
                        self.assertEqual(
                            (stored.access_token_encrypted, stored.refresh_token_encrypted, stored.session_token_encrypted),
                            ciphertexts,
                        )
                        self.assertEqual((stored.status, stored.error_count), ("error", 2))
