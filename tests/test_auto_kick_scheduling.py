import itertools
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import main
from app.database import Base
from app.dependencies.auth import require_admin
from app.models import Setting
from app.routes import admin
from app.services.settings import settings_service
from app.services.warranty import WarrantyService


class FakeScheduler:
    """只记录调度变更，避免测试启动真实 APScheduler。"""

    def __init__(self):
        self.jobs = {}
        self.add_calls = []
        self.reschedule_calls = []
        self.remove_calls = []
        self.start_calls = 0
        self.running = True

    def get_job(self, job_id):
        return self.jobs.get(job_id)

    def add_job(self, func, **kwargs):
        self.add_calls.append((func, kwargs))
        self.jobs[kwargs["id"]] = object()

    def reschedule_job(self, job_id, **kwargs):
        self.reschedule_calls.append((job_id, kwargs))

    def remove_job(self, job_id):
        self.remove_calls.append(job_id)
        self.jobs.pop(job_id, None)

    def start(self):
        self.start_calls += 1
        self.running = True

    @property
    def changed(self):
        return bool(self.add_calls or self.reschedule_calls or self.remove_calls)


class AutoKickSchedulingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings_service.clear_cache()
        self.directory = tempfile.TemporaryDirectory(prefix="auto-kick-scheduling-")
        self.path = Path(self.directory.name) / "settings.db"
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{self.path.as_posix()}")
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        self.scheduler = FakeScheduler()
        self.scheduler_patch = patch.object(main, "scheduler", self.scheduler)
        self.session_patch = patch.object(main, "AsyncSessionLocal", self.sessions)
        self.scheduler_patch.start()
        self.session_patch.start()

        async def test_db():
            async with self.sessions() as session:
                yield session

        async def test_admin():
            return {"username": "admin", "is_admin": True}

        main.app.dependency_overrides[admin.get_db] = test_db
        main.app.dependency_overrides[require_admin] = test_admin
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        main.app.dependency_overrides.pop(admin.get_db, None)
        main.app.dependency_overrides.pop(require_admin, None)
        self.session_patch.stop()
        self.scheduler_patch.stop()
        settings_service.clear_cache()
        await self.engine.dispose()
        self.directory.cleanup()

    async def _set_switches(self, main_enabled, unauthorized_enabled, admin_invited_enabled):
        async with self.sessions() as session:
            for key, value in {
                "warranty_auto_kick_enabled": main_enabled,
                "auto_kick_unauthorized_enabled": unauthorized_enabled,
                "auto_kick_admin_invited_enabled": admin_invited_enabled,
                "warranty_auto_kick_interval_hours": 9,
            }.items():
                setting = (
                    await session.execute(select(Setting).where(Setting.key == key))
                ).scalar_one_or_none()
                if setting is None:
                    session.add(Setting(key=key, value=str(value).lower()))
                else:
                    setting.value = str(value).lower()
            await session.commit()
        settings_service.clear_cache()

    @staticmethod
    def _payload(main_enabled, unauthorized_enabled, admin_invited_enabled):
        return {
            "enabled": main_enabled,
            "interval_hours": 9,
            "renewal_reminder_days": 7,
            "usage_period_days": 30,
            "unauthorized_enabled": unauthorized_enabled,
            "admin_invited_enabled": admin_invited_enabled,
            "admin_invited_period_days": 30,
        }

    async def test_all_switch_combinations_keep_startup_and_save_schedule_consistent(self):
        for enabled, unauthorized_enabled, admin_invited_enabled in itertools.product((False, True), repeat=3):
            with self.subTest(
                enabled=enabled,
                unauthorized_enabled=unauthorized_enabled,
                admin_invited_enabled=admin_invited_enabled,
            ):
                should_schedule = enabled or unauthorized_enabled or admin_invited_enabled
                response = await self.client.post(
                    "/admin/settings/warranty-auto-kick",
                    json=self._payload(enabled, unauthorized_enabled, admin_invited_enabled),
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual("warranty_auto_kick" in self.scheduler.jobs, should_schedule)

                self.scheduler.jobs.clear()
                self.scheduler.add_calls.clear()
                self.scheduler.reschedule_calls.clear()
                self.scheduler.remove_calls.clear()
                settings_service.clear_cache()
                startup_enabled, interval = await main.configure_warranty_auto_kick_job_from_settings()

                self.assertEqual(startup_enabled, should_schedule)
                self.assertEqual(interval, 9)
                self.assertEqual("warranty_auto_kick" in self.scheduler.jobs, should_schedule)

    async def test_all_disabled_removes_existing_shared_job(self):
        self.scheduler.jobs["warranty_auto_kick"] = object()

        interval = main.configure_warranty_auto_kick_job(False, 9, False, False)

        self.assertEqual(interval, 9)
        self.assertEqual(self.scheduler.remove_calls, ["warranty_auto_kick"])
        self.assertNotIn("warranty_auto_kick", self.scheduler.jobs)

    async def test_main_disabled_runs_only_the_enabled_child_job(self):
        warranty_stats = {
            "success": True, "scanned": 0, "expired_candidates": 0,
            "destroyed": 0, "skipped": 0, "failed": 0,
        }
        child_stats = {
            "success": True, "enabled": True, "scanned": 0,
            "kicked": 0, "skipped": 0, "failed": 0,
        }
        for unauthorized_enabled, admin_invited_enabled in ((True, False), (False, True)):
            with self.subTest(
                unauthorized_enabled=unauthorized_enabled,
                admin_invited_enabled=admin_invited_enabled,
            ):
                await self._set_switches(False, unauthorized_enabled, admin_invited_enabled)
                fake_service = type("FakeWarrantyService", (), {
                    "run_warranty_auto_kick": AsyncMock(return_value=warranty_stats),
                    "run_unauthorized_member_auto_kick": AsyncMock(return_value=child_stats),
                    "run_admin_invited_member_auto_kick": AsyncMock(return_value=child_stats),
                })()

                with patch("app.services.warranty.warranty_service", fake_service):
                    await main.scheduled_warranty_auto_kick()

                fake_service.run_warranty_auto_kick.assert_not_awaited()
                self.assertEqual(
                    fake_service.run_unauthorized_member_auto_kick.await_count,
                    int(unauthorized_enabled),
                )
                self.assertEqual(
                    fake_service.run_admin_invited_member_auto_kick.await_count,
                    int(admin_invited_enabled),
                )

    async def test_all_enabled_runs_all_three_jobs(self):
        await self._set_switches(True, True, True)
        warranty_stats = {
            "success": True, "scanned": 0, "expired_candidates": 0,
            "destroyed": 0, "skipped": 0, "failed": 0,
        }
        child_stats = {
            "success": True, "enabled": True, "scanned": 0,
            "kicked": 0, "skipped": 0, "failed": 0,
        }
        fake_service = type("FakeWarrantyService", (), {
            "run_warranty_auto_kick": AsyncMock(return_value=warranty_stats),
            "run_unauthorized_member_auto_kick": AsyncMock(return_value=child_stats),
            "run_admin_invited_member_auto_kick": AsyncMock(return_value=child_stats),
        })()

        with patch("app.services.warranty.warranty_service", fake_service):
            await main.scheduled_warranty_auto_kick()

        fake_service.run_warranty_auto_kick.assert_awaited_once()
        self.assertTrue(fake_service.run_warranty_auto_kick.await_args.kwargs["enforce_enabled"])
        fake_service.run_unauthorized_member_auto_kick.assert_awaited_once()
        fake_service.run_admin_invited_member_auto_kick.assert_awaited_once()

    async def test_failed_persistence_does_not_change_scheduler(self):
        self.scheduler.jobs["warranty_auto_kick"] = object()

        with patch.object(settings_service, "update_settings", new=AsyncMock(return_value=False)):
            response = await self.client.post(
                "/admin/settings/warranty-auto-kick",
                json=self._payload(False, False, False),
            )

        self.assertEqual(response.status_code, 500, response.text)
        self.assertIn("warranty_auto_kick", self.scheduler.jobs)
        self.assertFalse(self.scheduler.changed)

    async def test_enforced_main_toggle_stops_before_next_candidate(self):
        service = WarrantyService()
        scan_result = {"success": True, "total": 1, "codes": [{"code": "never-kick"}]}
        with patch.object(
            settings_service,
            "get_setting",
            new=AsyncMock(side_effect=["true", "false"]),
        ), patch.object(
            service,
            "scan_expired_warranty_codes",
            new=AsyncMock(return_value=scan_result),
        ) as scan, patch.object(
            service,
            "kick_and_destroy_expired_warranty_code",
            new=AsyncMock(),
        ) as kick:
            async with self.sessions() as session:
                result = await service.run_warranty_auto_kick(session, enforce_enabled=True)

        scan.assert_awaited_once()
        kick.assert_not_awaited()
        self.assertTrue(result["stopped_by_disabled"])
