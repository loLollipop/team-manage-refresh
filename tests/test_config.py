import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pydantic import ValidationError

from app.config import Settings


class SharedDotenvTests(unittest.TestCase):
    def test_default_admin_password_is_empty_until_first_secure_bootstrap(self):
        with patch.dict(os.environ, {}, clear=True):
            settings = Settings(_env_file=None)

        self.assertEqual(settings.admin_password, "")

    def test_shared_dotenv_accepts_deployment_variables_and_legacy_secret(self):
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text(
                "IMAGE=ghcr.io/lolollipop/team-manage-refresh:0.2.0\n"
                "PORT=9000\n"
                "FORWARDED_ALLOW_IPS=127.0.0.1\n"
                "APP_PORT=8123\n"
                "SECRET_KEY=legacy-deployment-secret\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=True):
                settings = Settings(_env_file=env_file)

        self.assertEqual(settings.app_port, 8123)
        self.assertEqual(settings.effective_session_secret_key, "legacy-deployment-secret")
        self.assertEqual(settings.effective_encryption_key, "legacy-deployment-secret")

    def test_shared_dotenv_still_validates_application_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text("IMAGE=local/test\nAPP_PORT=invalid\n", encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(ValidationError) as raised:
                    Settings(_env_file=env_file)

        self.assertEqual([error["loc"] for error in raised.exception.errors()], [("app_port",)])
