import json
import time
import unittest
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import httpx
import jwt
from fastapi import FastAPI
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.dependencies.auth import require_admin
from app.models import Team
from app.routes import admin
from app.services.encryption import encryption_service
from app.services.settings import settings_service


def make_token(email, *, expired=False, serial="1"):
    return jwt.encode(
        {"email": email, "exp": int(time.time()) + (-3600 if expired else 3600), "jti": serial},
        "synthetic-batch-import-test-signing-key",
        algorithm="HS256",
    )


class BatchImportTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the real text parser, HTTP stream, import service and SQLite writes."""

    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        app = FastAPI()
        app.include_router(admin.router)

        async def test_db():
            async with self.sessions() as session:
                yield session

        async def test_admin():
            return {"username": "admin", "is_admin": True}

        app.dependency_overrides[admin.get_db] = test_db
        app.dependency_overrides[require_admin] = test_admin
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.rejected_tokens = set()
        self.patches = ExitStack()
        remote = admin.team_service.chatgpt_service
        self.accounts = self.patches.enter_context(patch.object(
            remote, "get_account_info", new=AsyncMock(side_effect=self.account_info)
        ))
        for name, result in (
            ("get_members", {"success": True, "total": 1}),
            ("get_invites", {"success": True, "total": 0}),
            ("get_account_settings", {"success": True, "data": {}}),
        ):
            self.patches.enter_context(patch.object(remote, name, new=AsyncMock(return_value=result)))
        # A missing mock must fail locally rather than contact a real account.
        self.patches.enter_context(patch.object(
            remote, "_make_request", new=AsyncMock(side_effect=AssertionError("Unexpected remote request"))
        ))

    async def asyncTearDown(self):
        self.patches.close()
        await self.client.aclose()
        settings_service.clear_cache()
        await self.engine.dispose()

    async def account_info(self, token, *args, **kwargs):
        if token in self.rejected_tokens:
            return {"success": False, "accounts": [], "error": "Token revoked"}
        email = jwt.decode(token, options={"verify_signature": False})["email"].lower()
        return {"success": True, "accounts": [{
            "account_id": f"account-{email}", "name": "Fixture", "plan_type": "team",
            "subscription_plan": "team", "expires_at": None, "has_active_subscription": True,
        }], "error": None}

    async def import_lines(self, lines, *, pool="normal"):
        response = await self.client.post("/admin/teams/import", json={
            "import_type": "batch", "content": "\r\n".join(lines), "pool_type": pool,
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("application/x-ndjson", response.headers["content-type"])
        events = [json.loads(line) for line in response.text.splitlines()]
        self.assertEqual(events[0]["type"], "start")
        self.assertEqual(events[-1]["type"], "finish")
        progress = [event for event in events if event["type"] == "progress"]
        total = events[0]["total"]
        self.assertEqual([event["current"] for event in progress], list(range(1, total + 1)))
        self.assertTrue(all(event["total"] == total for event in progress))
        self.assertEqual(events[-1]["total"], total)
        self.assertEqual(events[-1]["success_count"] + events[-1]["failed_count"], total)
        async with self.sessions() as session:
            rows = (await session.execute(select(Team).order_by(Team.id))).scalars().all()
        return events, rows

    async def import_json(self, payload, *, pool="normal"):
        response = await self.client.post("/admin/teams/import", json={
            "import_type": "json", "content": json.dumps(payload), "pool_type": pool,
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("application/x-ndjson", response.headers["content-type"])
        events = [json.loads(line) for line in response.text.splitlines()]
        self.assertEqual(events[0]["type"], "start")
        self.assertEqual(events[-1]["type"], "finish")
        total = events[0]["total"]
        progress = [event for event in events if event["type"] == "progress"]
        self.assertEqual([event["current"] for event in progress], list(range(1, total + 1)))
        self.assertEqual(events[-1]["success_count"] + events[-1]["failed_count"], total)
        async with self.sessions() as session:
            rows = (await session.execute(select(Team).order_by(Team.id))).scalars().all()
        return events, rows

    async def test_expired_then_valid_same_email_imports_valid_token(self):
        old = make_token("same@example.com", expired=True)
        valid = make_token("same@example.com")
        events, rows = await self.import_lines([old, valid])
        self.assertEqual(events[-1], {"type": "finish", "total": 1, "success_count": 1, "failed_count": 0})
        self.assertEqual(len(rows), 1)
        self.assertEqual(encryption_service.decrypt_token(rows[0].access_token_encrypted), valid)
        self.accounts.assert_awaited_once()

    async def test_valid_then_expired_does_not_retry_after_success(self):
        valid = make_token("same@example.com")
        events, rows = await self.import_lines([valid, make_token("same@example.com", expired=True)])
        self.assertEqual(events[-1]["success_count"], 1)
        self.assertEqual(len(rows), 1)
        self.accounts.assert_awaited_once()

    async def test_unexpired_but_revoked_token_falls_back_to_next_candidate(self):
        revoked = make_token("same@example.com", serial="revoked")
        valid = make_token("same@example.com", serial="valid")
        self.rejected_tokens.add(revoked)
        events, rows = await self.import_lines([revoked, valid])
        self.assertEqual(events[-1]["success_count"], 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(encryption_service.decrypt_token(rows[0].access_token_encrypted), valid)
        self.assertEqual(self.accounts.await_count, 2)

    async def test_duplicate_failed_credentials_are_only_attempted_once(self):
        revoked = make_token("same@example.com", serial="revoked")
        valid = make_token("same@example.com", serial="valid")
        self.rejected_tokens.add(revoked)
        events, rows = await self.import_lines([revoked, revoked, valid, valid])
        self.assertEqual(events[-1]["success_count"], 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(self.accounts.await_count, 2)

    async def test_all_candidates_fail_once_and_other_email_still_imports(self):
        expired = make_token("bad@example.com", expired=True)
        revoked = make_token("bad@example.com", serial="revoked")
        self.rejected_tokens.add(revoked)
        events, rows = await self.import_lines([expired, revoked, make_token("good@example.com")])
        self.assertEqual(events[-1], {"type": "finish", "total": 2, "success_count": 1, "failed_count": 1})
        self.assertIn("Token revoked", events[1]["last_result"]["error"])
        self.assertEqual([row.email for row in rows], ["good@example.com"])

    async def test_email_grouping_ignores_case_in_welfare_pool(self):
        events, rows = await self.import_lines([
            make_token("Owner@example.com", expired=True), make_token("owner@example.com"),
            make_token("another@example.com"),
        ], pool="welfare")
        self.assertEqual(events[-1], {"type": "finish", "total": 2, "success_count": 2, "failed_count": 0})
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row.pool_type == "welfare" for row in rows))

    async def test_two_valid_tokens_for_same_email_import_only_once(self):
        first = make_token("same@example.com", serial="first")
        second = make_token("same@example.com", serial="second")
        events, rows = await self.import_lines([first, second])
        self.assertEqual(events[-1]["total"], 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(encryption_service.decrypt_token(rows[0].access_token_encrypted), first)
        self.accounts.assert_awaited_once()

    async def test_same_at_with_refresh_credentials_is_not_discarded(self):
        expired = make_token("same@example.com", expired=True)
        valid = make_token("same@example.com")
        with patch.object(admin.team_service.chatgpt_service, "refresh_access_token_with_refresh_token",
                          new=AsyncMock(return_value={
                              "success": True, "access_token": valid, "id_token": valid,
                              "refresh_token": "rt-rotated",
                          })) as refreshed:
            events, rows = await self.import_lines([expired, f"{expired}----rt-fixture----app_fixture"])
        self.assertEqual(events[-1]["success_count"], 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(encryption_service.decrypt_token(rows[0].access_token_encrypted), valid)
        self.assertEqual(encryption_service.decrypt_token(rows[0].refresh_token_encrypted), "rt-rotated")
        self.assertEqual(refreshed.await_args.args[:2], ("rt-fixture", "app_fixture"))

    async def test_refresh_only_line_without_email_is_not_dropped(self):
        valid = make_token("refresh@example.com")
        with patch.object(admin.team_service.chatgpt_service, "refresh_access_token_with_refresh_token",
                          new=AsyncMock(return_value={"success": True, "access_token": valid, "id_token": valid})):
            events, rows = await self.import_lines(["rt-fixture----app_fixture"])
        self.assertEqual(events[-1]["total"], 1)
        self.assertEqual(events[-1]["success_count"], 1)
        self.assertEqual([row.email for row in rows], ["refresh@example.com"])

    async def test_multiple_active_teams_for_one_email_are_counted_once(self):
        token = make_token("same@example.com", serial="first")
        second = make_token("same@example.com", serial="second")
        account_ids = ["11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"]
        self.accounts.side_effect = None
        self.accounts.return_value = {"success": True, "accounts": [{
            "account_id": account_id, "name": "Fixture", "plan_type": "team",
            "subscription_plan": "team", "expires_at": None, "has_active_subscription": True,
        } for account_id in account_ids], "error": None}
        events, rows = await self.import_lines([
            f"{token}----{account_ids[0]}", f"{second}----{account_ids[1]}",
        ])
        self.assertEqual(events[-1], {"type": "finish", "total": 1, "success_count": 1, "failed_count": 0})
        self.assertEqual([row.account_id for row in rows], account_ids)
        self.assertTrue(all(encryption_service.decrypt_token(row.access_token_encrypted) == token for row in rows))
        self.accounts.assert_awaited_once()

    async def test_failed_candidate_rolls_back_before_next_candidate(self):
        first = make_token("same@example.com", serial="first")
        valid = make_token("same@example.com", serial="valid")
        async with self.engine.begin() as connection:
            await connection.execute(text("""
                CREATE TRIGGER reject_fixture BEFORE INSERT ON teams
                WHEN NEW.team_name = 'reject-fixture'
                BEGIN SELECT RAISE(ABORT, 'simulated insert failure'); END
            """))

        async def two_accounts(token, *args, **kwargs):
            return {"success": True, "accounts": [{
                "account_id": f"account-{index}",
                "name": "reject-fixture" if token == first and index == 2 else "Fixture",
                "plan_type": "team", "subscription_plan": "team",
                "expires_at": None, "has_active_subscription": True,
            } for index in (1, 2)], "error": None}

        self.accounts.side_effect = two_accounts
        events, rows = await self.import_lines([first, valid])
        self.assertEqual(events[-1], {"type": "finish", "total": 1, "success_count": 1, "failed_count": 0})
        self.assertEqual([row.account_id for row in rows], ["account-1", "account-2"])
        self.assertTrue(all(encryption_service.decrypt_token(row.access_token_encrypted) == valid for row in rows))
        self.assertEqual(self.accounts.await_count, 2)

    async def test_json_expired_candidate_uses_valid_nested_candidate_once(self):
        expired = make_token("same@example.com", expired=True)
        valid = make_token("same@example.com", serial="valid")
        events, rows = await self.import_json([
            {"token": {"access_token": expired}},
            {"metadata": {"access_token": valid}},
        ])
        self.assertEqual(events[-1], {"type": "finish", "total": 1, "success_count": 1, "failed_count": 0})
        self.assertEqual(len(rows), 1)
        self.assertEqual(encryption_service.decrypt_token(rows[0].access_token_encrypted), valid)
        self.accounts.assert_awaited_once()

    async def test_json_duplicate_and_post_success_candidates_are_not_reimported(self):
        first = make_token("same@example.com", serial="first")
        second = make_token("same@example.com", serial="second")
        events, rows = await self.import_json([
            {"access_token": first, "email": " Same@Example.com "},
            {"access_token": first, "email": "same@example.com"},
            {"access_token": second, "email": "same@example.com"},
        ])
        self.assertEqual(events[-1], {"type": "finish", "total": 1, "success_count": 1, "failed_count": 0})
        self.assertEqual(len(rows), 1)
        self.assertEqual(encryption_service.decrypt_token(rows[0].access_token_encrypted), first)
        self.accounts.assert_awaited_once()

    async def test_json_failed_candidate_continues_to_next_same_email_candidate(self):
        revoked = make_token("same@example.com", serial="revoked")
        valid = make_token("same@example.com", serial="valid")
        self.rejected_tokens.add(revoked)
        events, rows = await self.import_json([
            {"access_token": revoked}, {"access_token": valid},
        ])
        self.assertEqual(events[-1], {"type": "finish", "total": 1, "success_count": 1, "failed_count": 0})
        self.assertEqual(len(rows), 1)
        self.assertEqual(encryption_service.decrypt_token(rows[0].access_token_encrypted), valid)
        self.assertEqual(self.accounts.await_count, 2)
