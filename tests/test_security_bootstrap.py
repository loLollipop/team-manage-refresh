import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # Ensure the settings table is registered on Base metadata.
import reset_admin_password
from app.database import Base
from app.models import Setting
from app.services.auth import auth_service
from app.utils.security import validate_new_password


class PasswordValidationTests(unittest.TestCase):
    def test_rejects_short_and_example_passwords(self):
        for password in ("", "admin123", "password123", "x" * 1025, " " * 16, "a" * 16):
            with self.subTest(password=password[:12]):
                with self.assertRaises(ValueError):
                    validate_new_password(password)

    def test_accepts_strong_password(self):
        validate_new_password("An-Admin-Password!2026")


class ResetPasswordTests(unittest.IsolatedAsyncioTestCase):
    async def test_cli_rejects_password_arguments_without_prompting(self):
        with patch("reset_admin_password.sys.argv", ["reset_admin_password.py", "not-allowed"]), patch(
            "reset_admin_password.getpass.getpass"
        ) as prompt:
            self.assertEqual(reset_admin_password.main(), 1)
        prompt.assert_not_called()

    async def test_core_reset_rotates_session_version(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "reset.db"
            engine = create_async_engine(f"sqlite+aiosqlite:///{database_path.as_posix()}")
            session_factory = async_sessionmaker(engine, expire_on_commit=False)
            try:
                async with engine.begin() as connection:
                    await connection.run_sync(Base.metadata.create_all)

                async with session_factory() as session:
                    self.assertTrue(
                        await auth_service.set_admin_password_hash(
                            auth_service.hash_password("Old-Admin-Password!2026"), session
                        )
                    )
                    old_version = await auth_service.get_admin_session_version(session)

                with patch("reset_admin_password.AsyncSessionLocal", session_factory):
                    self.assertTrue(
                        await reset_admin_password.reset_admin_password(
                            "New-Admin-Password!2026"
                        )
                    )

                async with session_factory() as session:
                    password_hash = await auth_service.get_admin_password_hash(session)
                    new_version = await auth_service.get_admin_session_version(session)
                self.assertTrue(auth_service.verify_password("New-Admin-Password!2026", password_hash))
                self.assertNotEqual(old_version, new_version)
            finally:
                await engine.dispose()
