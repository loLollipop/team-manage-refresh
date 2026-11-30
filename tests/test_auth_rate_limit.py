import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, HTTPException, Request
import httpx
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.routes import auth
from app.main import http_exception_handler


class LoginRateLimitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = FastAPI()
        self.app.add_middleware(SessionMiddleware, secret_key="test-session-secret")
        self.app.include_router(auth.router)
        self.app.add_exception_handler(StarletteHTTPException, http_exception_handler)

        async def fake_db():
            yield None

        self.app.dependency_overrides[auth.get_db] = fake_db
        self.failures_patch = patch.dict(auth._login_failures, {}, clear=True)
        self.failures_patch.start()
        self.addCleanup(self.failures_patch.stop)

    async def test_changing_forwarded_header_cannot_bypass_login_limit(self):
        transport = httpx.ASGITransport(app=self.app, client=("198.51.100.10", 12345))
        verify = AsyncMock(return_value={"success": False, "error": "密码错误"})
        with patch.object(auth.auth_service, "verify_admin_login", verify):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                for index in range(auth._LOGIN_MAX_FAILURES):
                    response = await client.post(
                        "/auth/login",
                        json={"password": "wrong-password"},
                        headers={"X-Forwarded-For": f"203.0.113.{index + 1}"},
                    )
                    self.assertEqual(response.status_code, 401)

                response = await client.post(
                    "/auth/login",
                    json={"password": "wrong-password"},
                    headers={"X-Forwarded-For": "203.0.113.200"},
                )

        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response.headers["Retry-After"]), 0)
        self.assertEqual(verify.await_count, auth._LOGIN_MAX_FAILURES)
        self.assertEqual(set(auth._login_failures), {"198.51.100.10"})

    async def test_http_exception_handler_preserves_retry_after(self):
        @self.app.get("/limited")
        async def limited():
            raise HTTPException(status_code=429, detail="等待后重试", headers={"Retry-After": "60"})

        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/limited")

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json(), {"detail": "等待后重试"})
        self.assertEqual(response.headers.get("Retry-After"), "60")

    async def test_only_uvicorn_trusted_proxy_can_set_client_address(self):
        application = ProxyHeadersMiddleware(self.app, trusted_hosts=["192.0.2.10"])
        verify = AsyncMock(return_value={"success": False, "error": "密码错误"})
        with patch.object(auth.auth_service, "verify_admin_login", verify):
            for peer, expected in [
                ("192.0.2.10", "203.0.113.10"),
                ("198.51.100.10", "198.51.100.10"),
            ]:
                with self.subTest(peer=peer):
                    auth._login_failures.clear()
                    transport = httpx.ASGITransport(app=application, client=(peer, 12345))
                    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                        response = await client.post(
                            "/auth/login",
                            json={"password": "wrong-password"},
                            headers={"X-Forwarded-For": "203.0.113.10"},
                        )
                    self.assertEqual(response.status_code, 401)
                    self.assertEqual(set(auth._login_failures), {expected})

    def test_missing_peer_ignores_forwarded_header(self):
        request = Request(
            {
                "type": "http",
                "client": None,
                "headers": [(b"x-forwarded-for", b"203.0.113.10")],
            }
        )
        self.assertEqual(auth._client_key(request), "unknown")
