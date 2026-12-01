import unittest
from unittest.mock import AsyncMock, patch

from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from app import database
from app import main
from app import db_migrations


class _AsyncContext:
    def __init__(self, value=None, error=None):
        self.value = value
        self.error = error

    async def __aenter__(self):
        if self.error is not None:
            raise self.error
        return self.value

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeConnection:
    def __init__(self):
        self.execute = AsyncMock()
        self.run_sync = AsyncMock()


class _FakeEngine:
    def __init__(self, connection=None, error=None):
        self.connection = connection
        self.error = error

    def begin(self):
        return _AsyncContext(self.connection, self.error)

    def connect(self):
        return _AsyncContext(self.connection, self.error)


class DatabaseCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_init_db_does_not_run_sqlite_pragma_for_non_sqlite_database(self):
        connection = _FakeConnection()
        engine = _FakeEngine(connection=connection)

        with patch("app.database._is_sqlite", False), patch("app.database.engine", engine):
            await database.init_db()

        connection.execute.assert_not_awaited()
        connection.run_sync.assert_awaited_once()


class MigrationCompatibilityTests(unittest.TestCase):
    def test_get_db_path_returns_none_for_non_sqlite_database(self):
        with patch(
            "app.config.settings.database_url",
            "postgresql+asyncpg://user:password@db.example.com/app",
        ):
            self.assertIsNone(db_migrations.get_db_path())

    def test_get_db_path_returns_none_for_in_memory_sqlite_database(self):
        with patch(
            "app.config.settings.database_url",
            "sqlite+aiosqlite:///:memory:",
        ):
            self.assertIsNone(db_migrations.get_db_path())


class StartupAndHealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_lifespan_fails_before_starting_jobs_when_admin_initialization_returns_false(self):
        with patch.object(main.settings, "session_secret_key", "s" * 32), patch(
            "app.main.init_db", new=AsyncMock()
        ), patch(
            "app.db_migrations.run_auto_migration"
        ), patch("app.main.AsyncSessionLocal", return_value=_AsyncContext()), patch.object(
            main.auth_service, "initialize_admin_password", new=AsyncMock(return_value=False)
        ), patch(
            "app.main.configure_proactive_refresh_job_from_settings", new=AsyncMock()
        ) as refresh, patch(
            "app.main.configure_periodic_team_sync_job_from_settings", new=AsyncMock()
        ) as sync, patch(
            "app.main.configure_warranty_auto_kick_job_from_settings", new=AsyncMock()
        ) as auto_kick:
            with self.assertRaisesRegex(RuntimeError, "数据库初始化失败") as raised:
                async with main.lifespan(main.app):
                    self.fail("启动流程越过了初始化失败")

        self.assertIsInstance(raised.exception.__cause__, RuntimeError)
        self.assertIn("管理员密码初始化失败", str(raised.exception.__cause__))
        refresh.assert_not_awaited()
        sync.assert_not_awaited()
        auto_kick.assert_not_awaited()

    async def test_default_key_warnings_use_effective_session_and_encryption_keys(self):
        default_key = "your-secret-key-here-change-in-production"
        for session_key, encryption_key, expected in [
            ("s" * 32, "e" * 32, []),
            ("", "e" * 32, ["SESSION_SECRET_KEY"]),
            ("s" * 32, "", ["ENCRYPTION_KEY"]),
        ]:
            with self.subTest(session_key=session_key, encryption_key=encryption_key):
                with patch.object(main.settings, "secret_key", default_key), patch.object(
                    main.settings, "session_secret_key", session_key
                ), patch.object(main.settings, "encryption_key", encryption_key), patch.object(
                    main.settings, "debug", True
                ), patch.object(main.settings, "session_cookie_secure", True), patch(
                    "app.main.init_db", new=AsyncMock(side_effect=RuntimeError("stop before database"))
                ), patch("app.main.logger") as logger:
                    with self.assertRaises(RuntimeError):
                        async with main.lifespan(main.app):
                            pass

                warnings = [call.args[0] for call in logger.warning.call_args_list]
                self.assertEqual(len(warnings), len(expected))
                for message, variable in zip(warnings, expected):
                    self.assertIn(variable, message)

    async def test_lifespan_rejects_short_session_secret_in_production(self):
        with patch.object(main.settings, "debug", False), patch.object(
            main.settings, "session_secret_key", "too-short"
        ), patch.object(main.settings, "secret_key", "fallback"), patch(
            "app.main.init_db", new=AsyncMock()
        ) as init_db:
            with self.assertRaisesRegex(RuntimeError, "SESSION_SECRET_KEY"):
                async with main.lifespan(main.app):
                    pass

        init_db.assert_not_awaited()

    async def test_lifespan_allows_short_session_secret_in_debug_with_warning(self):
        with patch.object(main.settings, "debug", True), patch.object(
            main.settings, "session_secret_key", "too-short"
        ), patch.object(main.settings, "secret_key", "fallback"), patch.object(
            main.settings, "encryption_key", "encryption-key-for-tests"
        ), patch.object(main.settings, "session_cookie_secure", True), patch(
            "app.main.init_db", new=AsyncMock(side_effect=RuntimeError("stop before database"))
        ), patch("app.main.logger") as logger:
            with self.assertRaises(RuntimeError):
                async with main.lifespan(main.app):
                    pass

        self.assertIn("DEBUG=True", logger.warning.call_args.args[0])

    async def test_lifespan_rejects_existing_admin123_hash_with_local_reset_guidance(self):
        default_password_hash = main.auth_service.hash_password("admin123")
        with patch.object(main.settings, "session_secret_key", "s" * 32), patch(
            "app.main.init_db", new=AsyncMock()
        ), patch("app.db_migrations.run_auto_migration"), patch(
            "app.main.AsyncSessionLocal", return_value=_AsyncContext()
        ), patch.object(
            main.auth_service, "initialize_admin_password", new=AsyncMock(return_value=True)
        ), patch.object(
            main.auth_service, "get_admin_password_hash", new=AsyncMock(return_value=default_password_hash)
        ):
            with self.assertRaisesRegex(RuntimeError, "reset_admin_password.py") as raised:
                async with main.lifespan(main.app):
                    pass

        self.assertIn("旧默认值 admin123", str(raised.exception.__cause__))

    async def test_lifespan_fails_fast_when_database_initialization_fails(self):
        with patch.object(main.settings, "session_secret_key", "s" * 32), patch(
            "app.main.init_db",
            new=AsyncMock(side_effect=RuntimeError("database unavailable")),
        ):
            with self.assertRaisesRegex(RuntimeError, "数据库初始化失败"):
                async with main.lifespan(main.app):
                    pass

    async def test_health_check_returns_503_when_database_cannot_be_reached(self):
        engine = _FakeEngine(error=SQLAlchemyError("database unavailable"))

        with patch("app.main.engine", engine, create=True):
            response = await main.health_check()

        self.assertIsInstance(response, JSONResponse)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.body, b'{"status":"unhealthy"}')
