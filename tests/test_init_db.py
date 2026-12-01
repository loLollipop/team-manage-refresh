from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from app.services.auth import auth_service


BASE_DIR = Path(__file__).resolve().parent.parent


class DatabaseInitializationCommandTests(unittest.TestCase):
    STRONG_PASSWORD = "Initial-Admin-Password!2026"

    def run_init(self, database_path, password):
        env = os.environ.copy()
        env.update(
            DATABASE_URL=f"sqlite+aiosqlite:///{database_path.as_posix()}",
            ADMIN_PASSWORD=password,
            PYTHONIOENCODING="utf-8",
        )
        return subprocess.run(
            [sys.executable, str(BASE_DIR / "init_db.py")],
            cwd=BASE_DIR,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )

    def assert_init_succeeded(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def read_settings(self, database_path):
        with closing(sqlite3.connect(database_path)) as connection:
            return dict(connection.execute("SELECT key, value FROM settings"))

    def test_initialization_creates_missing_parent_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "data" / "nested" / "team.db"
            self.assert_init_succeeded(self.run_init(database_path, self.STRONG_PASSWORD))
            self.assertEqual(self.read_settings(database_path)["initialized"], "true")

    def test_long_password_uses_auth_service_hash_and_repeat_preserves_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "team.db"
            password = "长密码" * 12
            self.assert_init_succeeded(self.run_init(database_path, password))
            original_settings = self.read_settings(database_path)
            password_hash = original_settings["admin_password_hash"]
            self.assertEqual(auth_service._verify_password_detailed(password, password_hash), "primary")
            self.assertFalse(auth_service.verify_password(password + "different", password_hash))

            self.assert_init_succeeded(self.run_init(database_path, "replacement-password"))
            self.assertEqual(self.read_settings(database_path), original_settings)

    def test_initialization_preserves_existing_settings_without_initialized_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "team.db"
            self.assert_init_succeeded(self.run_init(database_path, self.STRONG_PASSWORD))
            with closing(sqlite3.connect(database_path)) as connection:
                connection.execute("DELETE FROM settings WHERE key = 'initialized'")
                connection.execute("UPDATE settings SET value = 'WARNING' WHERE key = 'log_level'")
                connection.execute("DELETE FROM settings WHERE key = 'default_team_max_members'")
                connection.commit()
            original_settings = self.read_settings(database_path)

            self.assert_init_succeeded(self.run_init(database_path, "Replacement-Admin-Password!2026"))
            current_settings = self.read_settings(database_path)
            self.assertEqual(current_settings["initialized"], "true")
            self.assertEqual(current_settings["default_team_max_members"], "6")
            for key, value in original_settings.items():
                self.assertEqual(current_settings[key], value)

    def test_initialization_rejects_empty_or_default_first_admin_password(self):
        for password in ("", "admin123"):
            with self.subTest(password=password or "empty"), tempfile.TemporaryDirectory() as directory:
                database_path = Path(directory) / "team.db"
                result = self.run_init(database_path, password)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("管理员密码", result.stderr)
