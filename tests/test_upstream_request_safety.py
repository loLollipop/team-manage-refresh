import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from app.config import settings
from app.services.chatgpt import ChatGPTService


class FakeRemoteSession:
    def __init__(self, *, post_responses=(), get_responses=()):
        self.post_responses = list(post_responses)
        self.get_responses = list(get_responses)
        self.post_calls = []
        self.get_calls = []

    async def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        return self._next(self.post_responses)

    async def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        return self._next(self.get_responses)

    @staticmethod
    def _next(responses):
        response = responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


class UpstreamRequestSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.service = ChatGPTService()
        self.service.MAX_RETRIES = 2
        self.remote = FakeRemoteSession()
        self.session_patch = patch.object(
            self.service, "_get_session", new=AsyncMock(return_value=self.remote)
        )
        self.session_patch.start()

    async def asyncTearDown(self):
        self.session_patch.stop()
        await self.service.close()

    async def invite(self):
        return await self.service.send_invite(
            "access-token", "account-id", "member@example.com", db_session=MagicMock()
        )

    async def test_timeout_sends_one_post_and_marks_outcome_unknown(self):
        self.remote.post_responses = [TimeoutError("upstream timeout")]

        result = await self.invite()

        self.assertEqual(len(self.remote.post_calls), 1)
        self.assertFalse(result["success"])
        self.assertTrue(result["outcome_unknown"])
        self.assertEqual(result["status_code"], 0)

    async def test_server_error_sends_one_post_and_marks_outcome_unknown(self):
        self.remote.post_responses = [httpx.Response(500, text="unavailable")]

        result = await self.invite()

        self.assertEqual(len(self.remote.post_calls), 1)
        self.assertFalse(result["success"])
        self.assertTrue(result["outcome_unknown"])
        self.assertEqual(result["status_code"], 500)

    async def test_client_rejection_is_a_known_non_successful_outcome(self):
        self.remote.post_responses = [httpx.Response(400, text="invalid recipient")]

        result = await self.invite()

        self.assertEqual(len(self.remote.post_calls), 1)
        self.assertFalse(result["success"])
        self.assertFalse(result["outcome_unknown"])
        self.assertEqual(result["data"]["account_invites"], [])

    async def test_nonempty_account_invites_confirms_success(self):
        self.remote.post_responses = [httpx.Response(201, json={
            "account_invites": [{"email": "member@example.com"}],
        })]

        result = await self.invite()

        self.assertEqual(len(self.remote.post_calls), 1)
        self.assertTrue(result["success"])
        self.assertFalse(result["outcome_unknown"])

    async def test_malformed_2xx_response_is_unknown(self):
        self.remote.post_responses = [httpx.Response(
            200, content=b"not-json", headers={"content-type": "application/json"}
        )]

        result = await self.invite()

        self.assertEqual(len(self.remote.post_calls), 1)
        self.assertFalse(result["success"])
        self.assertTrue(result["outcome_unknown"])

    async def test_empty_account_invites_is_a_known_non_successful_outcome(self):
        self.remote.post_responses = [httpx.Response(200, json={"account_invites": []})]

        result = await self.invite()

        self.assertEqual(len(self.remote.post_calls), 1)
        self.assertFalse(result["success"])
        self.assertFalse(result["outcome_unknown"])
        self.assertEqual(result["data"]["account_invites"], [])

    async def test_get_requests_keep_retry_behavior(self):
        self.remote.get_responses = [
            TimeoutError("temporary failure"),
            httpx.Response(200, json={"items": []}),
        ]
        with patch("app.services.chatgpt.asyncio.sleep", new=AsyncMock()):
            result = await self.service._make_request(
                "GET", "https://upstream.test/resource", {}, db_session=MagicMock()
            )

        self.assertTrue(result["success"])
        self.assertEqual(len(self.remote.get_calls), 2)

    async def test_http_timeout_response_is_unknown_and_never_reposted(self):
        self.remote.post_responses = [httpx.Response(408, text="request timed out")]
        result = await self.invite()
        self.assertTrue(result["outcome_unknown"])
        self.assertEqual(len(self.remote.post_calls), 1)

    async def test_invalid_remote_lists_never_prove_absence(self):
        for payload in ({}, {"items": None}, {"items": ["bad"]}):
            for method in (self.service.get_members, self.service.get_invites):
                with self.subTest(payload=payload, method=method.__name__):
                    self.remote.get_responses = [httpx.Response(200, json=payload)]
                    result = await method("at", "account", MagicMock())
                    self.assertFalse(result["success"])

    async def test_incomplete_member_pagination_is_not_an_empty_team(self):
        self.remote.get_responses = [httpx.Response(200, json={"items": [], "total": 2})]
        result = await self.service.get_members("at", "account", MagicMock())
        self.assertFalse(result["success"])
        self.assertEqual(len(self.remote.get_calls), 1)


class UpstreamTlsConfigurationTests(unittest.TestCase):
    def test_default_session_uses_platform_certificate_trust(self):
        with patch("app.services.chatgpt.AsyncSession") as constructor, patch.object(
            settings, "upstream_ca_file", ""
        ):
            ChatGPTService()._build_session("chrome110", None)

        self.assertIs(constructor.call_args.kwargs["verify"], True)

    def test_session_uses_configured_upstream_ca_bundle(self):
        ca_path = "C:/test-ca/private-upstream.pem"
        with patch("app.services.chatgpt.AsyncSession") as constructor, patch.object(
            settings, "upstream_ca_file", ca_path
        ):
            ChatGPTService()._build_session("chrome110", None)

        self.assertEqual(constructor.call_args.kwargs["verify"], ca_path)
