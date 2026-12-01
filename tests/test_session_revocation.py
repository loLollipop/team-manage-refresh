import base64
from contextlib import asynccontextmanager
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import Depends, FastAPI
import httpx
from itsdangerous import TimestampSigner
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.middleware.sessions import SessionMiddleware

from app.database import Base
from app.dependencies.auth import require_admin
from app.models import Setting
from app.routes import auth
from app.services.auth import auth_service
from app.services.settings import settings_service


class SessionRevocationTests(unittest.IsolatedAsyncioTestCase):
    OLD_PASSWORD = "old-password"
    NEW_PASSWORD = "new-password"
    SESSION_SECRET = "test-session-secret"
    API_KEY = "test-api-key"

    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        db_path = Path(self.temp_dir.name) / "auth.db"
        self.engine = create_async_engine(
            f"sqlite+aiosqlite:///{db_path.as_posix()}",
            connect_args={"timeout": 5},
        )
        self.sessions = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.sessions() as db:
            db.add_all([
                Setting(
                    key=auth_service._PASSWORD_HASH_KEY,
                    value=auth_service.hash_password(self.OLD_PASSWORD),
                    description="管理员密码哈希",
                ),
                Setting(
                    key=auth_service._SESSION_VERSION_KEY,
                    value=auth_service._new_session_version(),
                    description="管理员会话撤销版本",
                ),
                Setting(key="api_key", value=self.API_KEY, description="API Key"),
            ])
            await db.commit()

        self.app = FastAPI()
        self.app.add_middleware(SessionMiddleware, secret_key=self.SESSION_SECRET)
        self.app.include_router(auth.router)

        @self.app.get("/protected")
        async def protected(current_user: dict = Depends(require_admin)):
            return {"username": current_user["username"]}

        async def test_db():
            async with self.sessions() as db:
                yield db

        self.app.dependency_overrides[auth.get_db] = test_db
        self.session_factory_patch = patch("app.database.AsyncSessionLocal", self.sessions)
        self.session_factory_patch.start()
        self.addCleanup(self.session_factory_patch.stop)
        settings_service.clear_cache()

    async def asyncTearDown(self):
        settings_service.clear_cache()
        await self.engine.dispose()

    def new_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://test",
        )

    async def login(self, client: httpx.AsyncClient, password: str = OLD_PASSWORD):
        return await client.post("/auth/login", json={"password": password})

    async def test_password_change_revokes_all_old_sessions_and_changes_credentials(self):
        async with self.new_client() as client_a, self.new_client() as client_b:
            self.assertEqual((await self.login(client_a)).status_code, 200)
            self.assertEqual((await self.login(client_b)).status_code, 200)
            self.assertEqual((await client_b.get("/protected")).status_code, 200)

            async with self.sessions() as db:
                old_version = await auth_service.get_admin_session_version(db)
            # 即使通用设置缓存仍保留旧版本，认证也必须直读共享数据库。
            settings_service._cache[auth_service._SESSION_VERSION_KEY] = old_version

            changed = await client_a.post(
                "/auth/change-password",
                json={"old_password": self.OLD_PASSWORD, "new_password": self.NEW_PASSWORD},
            )
            self.assertEqual(changed.status_code, 200, changed.text)

            self.assertEqual((await client_a.get("/auth/status")).json()["authenticated"], False)
            self.assertEqual((await client_b.get("/protected")).status_code, 401)
            status = await client_b.get("/auth/status")
            self.assertEqual(status.json(), {"authenticated": False, "user": None})
            stale_change = await client_b.post(
                "/auth/change-password",
                json={"old_password": self.NEW_PASSWORD, "new_password": "another-password"},
            )
            self.assertEqual(stale_change.status_code, 401)

        async with self.new_client() as fresh_client:
            self.assertEqual((await self.login(fresh_client, self.OLD_PASSWORD)).status_code, 401)
            self.assertEqual((await self.login(fresh_client, self.NEW_PASSWORD)).status_code, 200)
            self.assertEqual((await fresh_client.get("/protected")).status_code, 200)

    async def test_failed_password_change_does_not_revoke_existing_sessions(self):
        async with self.new_client() as client_a, self.new_client() as client_b:
            self.assertEqual((await self.login(client_a)).status_code, 200)
            self.assertEqual((await self.login(client_b)).status_code, 200)

            failed = await client_a.post(
                "/auth/change-password",
                json={"old_password": "wrong-password", "new_password": self.NEW_PASSWORD},
            )
            self.assertEqual(failed.status_code, 400)
            self.assertEqual((await client_b.get("/protected")).status_code, 200)
            self.assertTrue((await client_b.get("/auth/status")).json()["authenticated"])

    async def test_transaction_failure_rolls_back_password_and_revocation(self):
        async with self.new_client() as client_a, self.new_client() as client_b:
            self.assertEqual((await self.login(client_a)).status_code, 200)
            self.assertEqual((await self.login(client_b)).status_code, 200)

            async def failing_db():
                async with self.sessions() as db:
                    with patch.object(
                        db,
                        "commit",
                        new=AsyncMock(side_effect=SQLAlchemyError("commit failed")),
                    ):
                        yield db

            self.app.dependency_overrides[auth.get_db] = failing_db
            failed = await client_a.post(
                "/auth/change-password",
                json={"old_password": self.OLD_PASSWORD, "new_password": self.NEW_PASSWORD},
            )
            self.assertEqual(failed.status_code, 400)
            self.assertEqual((await client_b.get("/protected")).status_code, 200)

        async with self.sessions() as db:
            values = dict((await db.execute(
                select(Setting.key, Setting.value).where(
                    Setting.key.in_((
                        auth_service._PASSWORD_HASH_KEY,
                        auth_service._SESSION_VERSION_KEY,
                    ))
                )
            )).all())
        self.assertTrue(auth_service.verify_password(
            self.OLD_PASSWORD,
            values[auth_service._PASSWORD_HASH_KEY],
        ))
        self.assertFalse(auth_service.verify_password(
            self.NEW_PASSWORD,
            values[auth_service._PASSWORD_HASH_KEY],
        ))

    async def test_database_error_fails_closed_for_session_authentication(self):
        async with self.new_client() as client:
            self.assertEqual((await self.login(client)).status_code, 200)

            @asynccontextmanager
            async def broken_session():
                raise SQLAlchemyError("database unavailable")
                yield

            with patch("app.database.AsyncSessionLocal", new=lambda: broken_session()):
                self.assertEqual((await client.get("/protected")).status_code, 401)
                status = await client.get("/auth/status")
                self.assertEqual(status.json(), {"authenticated": False, "user": None})

    async def test_api_key_authentication_still_works_without_a_session(self):
        async with self.new_client() as client:
            response = await client.get("/protected", headers={"X-API-Key": self.API_KEY})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"username": "api_user"})

    async def test_cookie_without_session_version_is_rejected(self):
        old_session = {
            "user": {"username": "admin", "is_admin": True},
        }
        payload = base64.b64encode(json.dumps(old_session).encode("utf-8"))
        cookie = TimestampSigner(self.SESSION_SECRET).sign(payload).decode("utf-8")

        async with self.new_client() as client:
            client.cookies.set("session", cookie)
            self.assertEqual((await client.get("/protected")).status_code, 401)
            self.assertEqual(
                (await client.get("/auth/status")).json(),
                {"authenticated": False, "user": None},
            )

    async def test_login_cookie_contains_version_but_no_password_material(self):
        async with self.new_client() as client:
            response = await self.login(client)
            self.assertEqual(response.status_code, 200)
            signed_cookie = client.cookies["session"]

        unsigned = TimestampSigner(self.SESSION_SECRET).unsign(signed_cookie)
        session_data = json.loads(base64.b64decode(unsigned))
        self.assertIn("auth_session_version", session_data)
        self.assertNotIn("admin_password_hash", session_data)
        self.assertNotIn("password", json.dumps(session_data).lower())

    async def test_initialization_repairs_empty_auth_settings_without_duplicate_keys(self):
        for key in (auth_service._SESSION_VERSION_KEY, auth_service._PASSWORD_HASH_KEY):
            for empty_value in (None, ""):
                with self.subTest(key=key, empty_value=empty_value):
                    async with self.sessions() as db:
                        row = (await db.execute(select(Setting).where(Setting.key == key))).scalar_one()
                        row.value = empty_value
                        await db.commit()
                        before_hash, before_version = await auth_service._get_auth_snapshot(db)
                        with patch("app.services.auth.settings.admin_password", self.OLD_PASSWORD):
                            self.assertTrue(await auth_service.initialize_admin_password(db))
                        password_hash, version = await auth_service._get_auth_snapshot(db)
                        self.assertTrue(auth_service.verify_password(self.OLD_PASSWORD, password_hash))
                        self.assertTrue(version)
                        if key == auth_service._SESSION_VERSION_KEY:
                            self.assertEqual(password_hash, before_hash)
                        else:
                            self.assertNotEqual(version, before_version)


if __name__ == "__main__":
    unittest.main()
