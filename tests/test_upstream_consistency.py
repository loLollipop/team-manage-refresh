import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from app.services.chatgpt import ChatGPTService


class FakeRemoteSession:
    """Small async curl_cffi-shaped test double; never reaches the network."""

    def __init__(self, *, get_responses=(), post_responses=()):
        self.get_responses = list(get_responses)
        self.post_responses = list(post_responses)
        self.get_calls = []
        self.post_calls = []
        self.closed = False

    async def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        return self._next(self.get_responses)

    async def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        return self._next(self.post_responses)

    async def close(self):
        self.closed = True

    @staticmethod
    def _next(responses):
        response = responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


class BlockingRemoteSession(FakeRemoteSession):
    def __init__(self):
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        self.entered.set()
        await self.release.wait()
        return httpx.Response(200, json={"items": []})


class UpstreamConsistencyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.service = ChatGPTService()
        self.service.MAX_RETRIES = 3
        self.remote = FakeRemoteSession()
        self.get_session = patch.object(
            self.service, "_get_session", new=AsyncMock(return_value=self.remote)
        )
        self.get_session.start()

    async def asyncTearDown(self):
        self.get_session.stop()
        await self.service.close()

    async def request(self, method="GET", url="https://chatgpt.com/backend-api/test", **kwargs):
        return await self.service._make_request(
            method, url, {}, db_session=MagicMock(), **kwargs
        )

    async def test_normalized_identity_shares_429_cooldown_across_teams_and_session_clear(self):
        self.remote.get_responses = [httpx.Response(429, headers={"Retry-After": "37"})]
        identity = " Owner@Example.com "
        key = self.service._session_key(identity, team_id=1)
        self.service._sessions[key] = self.remote

        limited = await self.request(identifier=identity, team_id=1)
        await self.service.clear_session("owner@example.COM", team_id=1)
        blocked = await self.request(identifier="\tOWNER@example.com\n", team_id=99)

        self.assertEqual(limited["status_code"], 429)
        self.assertEqual(limited["retry_after"], 37)
        self.assertTrue(self.remote.closed)
        self.assertEqual(len(self.remote.get_calls), 1)
        self.assertEqual(blocked["error_code"], "upstream_cooldown")
        self.assertEqual(blocked["status_code"], 429)
        self.assertFalse(blocked["request_sent"])
        self.assertGreaterEqual(self.service.get_account_cooldown("owner@example.com")["retry_after"], 36)

    async def test_challenge_and_html_responses_stop_followup_requests(self):
        for response in (
            httpx.Response(403, headers={"cf-mitigated": "challenge"}),
            httpx.Response(200, headers={"content-type": "text/html"}, text="<html>challenge</html>"),
        ):
            with self.subTest(response=response.headers):
                self.remote.get_responses = [response]
                identifier = f"challenge-{len(self.remote.get_calls)}"
                first = await self.request(identifier=identifier)
                second = await self.request(identifier=identifier)
                self.assertEqual(first["error_code"], "upstream_challenge")
                self.assertEqual(second["error_code"], "upstream_cooldown")
                self.assertFalse(second["request_sent"])

    async def test_html_response_never_shortens_server_retry_after(self):
        for status in (429, 503):
            with self.subTest(status=status):
                identifier = f"long-wait-{status}@example.com"
                self.remote.get_responses = [httpx.Response(
                    status, headers={"content-type": "text/html", "retry-after": "7200"},
                    text="<html>temporarily unavailable</html>",
                )]
                result = await self.request(identifier=identifier)
                self.assertFalse(result["success"])
                self.assertGreaterEqual(result["retry_after"], 7200)
                self.assertGreaterEqual(self.service.get_account_cooldown(identifier)["retry_after"], 7199)

    async def test_non_json_200_cannot_succeed_and_invalid_invite_is_unknown(self):
        self.remote.get_responses = [httpx.Response(200, content=b"not-json")]
        result = await self.request(identifier="non-json@example.com")
        self.assertFalse(result["success"])
        self.assertEqual(result["error_code"], "upstream_invalid_response")

        self.remote.post_responses = [httpx.Response(200, json={"unexpected": True})]
        invite = await self.service.send_invite(
            "access-token", "account", "member@example.com", MagicMock(),
            identifier="invite@example.com",
        )
        self.assertFalse(invite["success"])
        self.assertTrue(invite["outcome_unknown"])
        self.assertEqual(len(self.remote.post_calls), 1)

    async def test_refresh_timeout_429_and_5xx_never_submit_to_fallback(self):
        cases = (
            (TimeoutError("timeout"), 0),
            (httpx.Response(429, headers={"Retry-After": "19"}), 429),
            (httpx.Response(503, text="unavailable"), 503),
        )
        for index, (response, status) in enumerate(cases):
            with self.subTest(status=status):
                self.remote.post_responses = [response]
                result = await self.service.refresh_access_token_with_refresh_token(
                    "refresh-token", "client", MagicMock(), identifier=f"refresh-{index}@example.com"
                )
                self.assertFalse(result["success"])
                self.assertEqual(result["status_code"], status)
                self.assertEqual(len(self.remote.post_calls), index + 1)
                self.assertEqual(
                    self.remote.post_calls[-1][0], "https://auth.openai.com/oauth/token"
                )

    async def test_400_requires_explicit_compatibility_error_for_fallback(self):
        for index, response in enumerate((
            httpx.Response(400, json={"error": "invalid_grant"}),
            httpx.Response(400, json={"error": "invalid_client"}),
            httpx.Response(400, text="invalid redirect URI"),
        )):
            with self.subTest(index=index):
                self.remote.post_responses = [response]
                result = await self.service.refresh_access_token_with_refresh_token(
                    f"rt-{index}", "client", MagicMock(), identifier=f"rejected-{index}",
                )
                self.assertFalse(result["success"])
                self.assertEqual(len(self.remote.post_calls), index + 1)

    async def test_concurrent_refresh_reuses_result_and_later_rotation_updates_cached_result(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def rotating_post(url, **kwargs):
            self.remote.post_calls.append((url, kwargs))
            if len(self.remote.post_calls) == 1:
                entered.set()
                await release.wait()
            number = len(self.remote.post_calls)
            return httpx.Response(200, json={"access_token": f"at-{number}", "refresh_token": f"rt-{number}"})

        self.remote.post = rotating_post

        async def refresh(rt="rt-original", team_id=1):
            return await self.service.refresh_access_token_with_refresh_token(
                rt, "client", MagicMock(), identifier="owner@example.com", team_id=team_id,
            )

        first = asyncio.create_task(refresh())
        await asyncio.wait_for(entered.wait(), 1)
        second = asyncio.create_task(refresh(team_id=2))
        await asyncio.sleep(0)
        release.set()
        results = await asyncio.wait_for(asyncio.gather(first, second), 1)
        self.assertEqual([result["refresh_token"] for result in results], ["rt-1", "rt-1"])
        self.assertEqual(len(self.remote.post_calls), 1)
        self.assertEqual((await refresh("rt-1"))["refresh_token"], "rt-2")
        self.assertEqual((await refresh())["refresh_token"], "rt-2")
        self.assertEqual(len(self.remote.post_calls), 2)

    async def test_invite_success_requires_the_requested_recipient(self):
        for index, invite in enumerate(({"id": "missing-email"}, {"email": "someone-else@example.com"})):
            with self.subTest(invite=invite):
                self.remote.post_responses = [httpx.Response(200, json={"account_invites": [invite]})]
                result = await self.service.send_invite(
                    "at", "account", "member@example.com", MagicMock(), identifier=f"recipient-{index}",
                )
                self.assertFalse(result["success"])
                self.assertTrue(result["outcome_unknown"])
        self.remote.post_responses = [httpx.Response(200, json={"account_invites": [{"email_address": " MEMBER@example.com "}]})]
        accepted = await self.service.send_invite("at", "account", "member@example.com", MagicMock(), identifier="recipient-match")
        self.assertTrue(accepted["success"])

    async def test_cancelled_refresh_does_not_allow_waiter_to_resubmit_old_token(self):
        entered = asyncio.Event()

        async def blocked_post(url, **kwargs):
            self.remote.post_calls.append((url, kwargs))
            entered.set()
            await asyncio.Event().wait()

        self.remote.post = blocked_post

        async def refresh():
            return await self.service.refresh_access_token_with_refresh_token(
                "old-rt", "client", MagicMock(), identifier="owner@example.com",
            )

        first = asyncio.create_task(refresh())
        await asyncio.wait_for(entered.wait(), 1)
        second = asyncio.create_task(refresh())
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        result = await asyncio.wait_for(second, 1)
        self.assertFalse(result["success"])
        self.assertFalse(result["request_sent"])
        self.assertEqual(len(self.remote.post_calls), 1)

    async def test_refresh_without_new_rt_keeps_latest_rt_for_late_waiters(self):
        self.remote.post_responses = [
            httpx.Response(200, json={"access_token": "at-1", "refresh_token": "rt-1"}),
            httpx.Response(200, json={"access_token": "at-2"}),
        ]
        async def refresh(rt):
            return await self.service.refresh_access_token_with_refresh_token(
                rt, "client", MagicMock(), identifier="owner@example.com",
            )
        await refresh("original-rt")
        await refresh("rt-1")
        result = await refresh("original-rt")
        self.assertEqual(result["access_token"], "at-2")
        self.assertEqual(result["refresh_token"], "rt-1")
        self.assertEqual(len(self.remote.post_calls), 2)

    async def test_compatible_400_falls_back_once_and_retains_fallback_rate_limit(self):
        self.remote.post_responses = [
            httpx.Response(400, json={"error": "unsupported"}),
            httpx.Response(429, headers={"Retry-After": "23"}),
        ]

        result = await self.service.refresh_access_token_with_refresh_token(
            "refresh-token", "client", MagicMock(), identifier="fallback@example.com"
        )
        blocked = await self.request(identifier=" FALLBACK@example.COM ", team_id=2)

        self.assertFalse(result["success"])
        self.assertEqual(result["status_code"], 429)
        self.assertEqual([call[0] for call in self.remote.post_calls], [
            "https://auth.openai.com/oauth/token", "https://auth0.openai.com/oauth/token",
        ])
        self.assertEqual(self.remote.post_calls[0][1]["json"]["refresh_token"], "refresh-token")
        self.assertEqual(self.remote.post_calls[1][1]["data"]["refresh_token"], "refresh-token")
        self.assertEqual(blocked["error_code"], "upstream_cooldown")
        self.assertFalse(blocked["request_sent"])

    async def test_session_token_refresh_uses_json_accept_and_shared_cooldown(self):
        self.remote.get_responses = [httpx.Response(429, headers={"Retry-After": "11"})]

        result = await self.service.refresh_access_token_with_session_token(
            "session-token", MagicMock(), account_id="account", identifier="session@example.com", team_id=1
        )
        blocked = await self.request(identifier=" SESSION@example.com ", team_id=2)

        self.assertEqual(result["status_code"], 429)
        headers = {
            str(key).lower(): value for key, value in self.remote.get_calls[0][1]["headers"].items()
        }
        self.assertEqual(headers["accept"], "application/json")
        self.assertEqual(blocked["error_code"], "upstream_cooldown")
        self.assertEqual(len(self.remote.get_calls), 1)

    async def test_oauth_code_exchange_is_submitted_once(self):
        self.remote.post_responses = [TimeoutError("connection interrupted")]

        result = await self.service.exchange_oauth_code(
            "one-time-code", "client", "https://localhost/callback", "verifier", MagicMock()
        )

        self.assertFalse(result["success"])
        self.assertEqual(len(self.remote.post_calls), 1)
        self.assertEqual(self.remote.post_calls[0][1]["json"]["code"], "one-time-code")

    async def test_headers_do_not_mutate_input_or_cross_auth_host_boundaries(self):
        supplied = {"Authorization": "Bearer token", "X-Trace": "original"}
        self.remote.get_responses = [httpx.Response(200, json={"ok": True})]
        result = await self.service._make_request(
            "GET", "https://auth.openai.com/oauth/userinfo", supplied,
            db_session=MagicMock(), identifier="headers@example.com",
        )

        self.assertTrue(result["success"])
        self.assertEqual(supplied, {"Authorization": "Bearer token", "X-Trace": "original"})
        auth_headers = {
            str(key).lower(): value for key, value in self.remote.get_calls[0][1]["headers"].items()
        }
        self.assertNotIn("origin", auth_headers)
        self.assertNotIn("referer", auth_headers)

        self.remote.post_responses = [httpx.Response(200, json={"ok": True})]
        beta = await self.service.toggle_beta_feature(
            "token", "account", "feature", True, MagicMock(), identifier="beta@example.com"
        )
        self.assertTrue(beta["success"])
        beta_headers = {
            str(key).lower(): value for key, value in self.remote.post_calls[-1][1]["headers"].items()
        }
        self.assertFalse(any("windows" in str(value).lower() for value in beta_headers.values()))

    async def test_session_retired_while_in_flight_closes_only_after_request_finishes(self):
        self.get_session.stop()
        remote = BlockingRemoteSession()
        identifier = "in-flight@example.com"
        key = self.service._session_key(identifier, team_id=7)
        self.service._sessions[key] = remote
        self.service._session_profiles[key] = "chrome110"
        self.service._session_proxy_signatures[key] = None
        self.get_session = patch.object(self.service, "_get_session", new=AsyncMock(return_value=remote))
        self.get_session.start()

        task = asyncio.create_task(self.request(identifier=identifier, team_id=7))
        await asyncio.wait_for(remote.entered.wait(), timeout=1)
        await self.service.clear_session(identifier, team_id=7)
        self.assertFalse(remote.closed)
        remote.release.set()
        result = await asyncio.wait_for(task, timeout=1)

        self.assertTrue(result["success"])
        self.assertTrue(remote.closed)

    async def test_session_creation_error_without_team_does_not_leak_proxy_url(self):
        secret_url = "https://proxy-user:proxy-password@proxy.example:8443/private"
        self.get_session.stop()
        with patch.object(self.service, "_get_session", new=AsyncMock(side_effect=RuntimeError(secret_url))):
            result = await self.request(identifier="error@example.com", team_id=None)

        self.assertFalse(result["success"])
        self.assertNotIn(secret_url, result["error"])
        self.assertNotIn("proxy-password", result["error"])
        self.assertIn("RuntimeError", result["error"])
