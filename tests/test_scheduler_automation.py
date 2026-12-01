import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import create_engine

from app import main
from app.database import Base
from app.db_migrations import run_auto_migration


class SchedulerAutomationTests(unittest.IsolatedAsyncioTestCase):
    async def test_late_job_runs_once_instead_of_skipping_a_cycle(self):
        scheduler = AsyncIOScheduler(timezone=main.settings.timezone, job_defaults=main.SCHEDULER_JOB_DEFAULTS)
        ran = asyncio.Event()
        calls = []

        async def job():
            calls.append(True)
            ran.set()

        try:
            with patch.object(main, "scheduler", scheduler), patch.object(main, "scheduled_proactive_refresh", job):
                main.configure_proactive_refresh_job(5)
                scheduler.modify_job("proactive_refresh_tokens", next_run_time=datetime.now(timezone.utc) - timedelta(minutes=16))
                await asyncio.wait_for(ran.wait(), 2)
                self.assertEqual(len(calls), 1)
        finally:
            if scheduler.running:
                scheduler.shutdown(wait=False)
                await asyncio.sleep(0)

    async def test_stock_check_runs_on_registration_without_a_redemption(self):
        scheduler = AsyncIOScheduler(timezone=main.settings.timezone, job_defaults=main.SCHEDULER_JOB_DEFAULTS)
        ran = asyncio.Event()

        async def check():
            ran.set()

        try:
            with patch.object(main, "scheduler", scheduler), patch(
                "app.services.notification.notification_service.check_and_notify_low_stock", new=AsyncMock(side_effect=check),
            ) as notify:
                main.configure_low_stock_job()
                await asyncio.wait_for(ran.wait(), 2)
                notify.assert_awaited_once()
                self.assertEqual(scheduler.get_job("low_stock_check").trigger.interval, timedelta(minutes=5))
        finally:
            if scheduler.running:
                scheduler.shutdown(wait=False)
                await asyncio.sleep(0)


class MembershipMigrationTests(unittest.TestCase):
    def test_existing_database_adds_nullable_membership_time_idempotently(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.db"
            engine = create_engine(f"sqlite:///{path.as_posix()}")
            try:
                Base.metadata.create_all(engine)
                with engine.begin() as connection:
                    connection.exec_driver_sql("ALTER TABLE team_email_mappings DROP COLUMN membership_started_at")
                    connection.exec_driver_sql("ALTER TABLE teams DROP COLUMN members_observed_at")
                    connection.exec_driver_sql(
                        "INSERT INTO team_email_mappings (team_id,email,status,source,is_admin_invited,missing_sync_count,created_at) "
                        "VALUES (1,'legacy@example.com','joined','sync',1,0,'2026-01-01 00:00:00')"
                    )
            finally:
                engine.dispose()
            with patch("app.db_migrations.get_db_path", return_value=path):
                run_auto_migration()
                run_auto_migration()
            with closing(sqlite3.connect(path)) as connection:
                names = [row[1] for row in connection.execute("PRAGMA table_info(team_email_mappings)")]
                self.assertEqual(names.count("membership_started_at"), 1)
                team_names = [row[1] for row in connection.execute("PRAGMA table_info(teams)")]
                self.assertEqual(team_names.count("members_observed_at"), 1)
                self.assertEqual(
                    connection.execute("SELECT created_at,membership_started_at FROM team_email_mappings").fetchone(),
                    ("2026-01-01 00:00:00", None),
                )
