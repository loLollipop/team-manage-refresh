"""
兑换流程服务 (Redeem Flow Service)
协调兑换码验证, Team 选择和加入 Team 的完整流程
"""
import logging
import asyncio
import traceback
import json
import uuid
import hashlib
from collections import defaultdict
from typing import Optional, Dict, Any, List, Set
from datetime import datetime, timedelta
from sqlalchemy import select, update, delete, func, text, or_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from app.database import AsyncSessionLocal

from app.models import RedemptionCode, RedemptionRecord, RedemptionAttempt, Team, Setting
from app.services.redemption import RedemptionService
from app.services.team import TeamService
from app.services.warranty import warranty_service
from app.services.notification import notification_service
from app.services.settings import (
    settings_service,
    WARRANTY_EXPIRATION_MODE_REFRESH_ON_REDEEM,
)
from app.utils.time_utils import get_now

logger = logging.getLogger(__name__)

ALREADY_IN_TEAM_KEYWORDS = ["already in workspace", "already in team", "already a member"]

# 全局兑换锁: 针对 code 进行加锁，防止同一个码并发进入兑换
# 使用引用计数管理，避免 defaultdict 永久持有每个见过的 key
_code_locks: Dict[Any, asyncio.Lock] = {}
_code_lock_refs: Dict[Any, int] = {}
_code_locks_guard = asyncio.Lock()

# 全局 Team 锁: 针对 Team 进行加锁，防止并发拉人导致的人数状态不同步
_team_locks: Dict[Any, asyncio.Lock] = {}
_team_lock_refs: Dict[Any, int] = {}
_team_locks_guard = asyncio.Lock()


class _KeyedLockManager:
    """按 key 分配 asyncio.Lock，使用引用计数在无使用者时自动释放。"""

    def __init__(self, locks: Dict[Any, asyncio.Lock], refs: Dict[Any, int], guard: asyncio.Lock):
        self._locks = locks
        self._refs = refs
        self._guard = guard

    def acquire(self, key: Any):
        return _KeyedLockContext(self, key)


class _KeyedLockContext:
    def __init__(self, manager: _KeyedLockManager, key: Any):
        self._manager = manager
        self._key = key
        self._lock: Optional[asyncio.Lock] = None

    async def __aenter__(self):
        async with self._manager._guard:
            lock = self._manager._locks.get(self._key)
            if lock is None:
                lock = asyncio.Lock()
                self._manager._locks[self._key] = lock
            self._manager._refs[self._key] = self._manager._refs.get(self._key, 0) + 1
            self._lock = lock
        await self._lock.acquire()
        return self._lock

    async def __aexit__(self, exc_type, exc, tb):
        try:
            self._lock.release()
        finally:
            async with self._manager._guard:
                new_refs = self._manager._refs.get(self._key, 1) - 1
                if new_refs <= 0:
                    self._manager._refs.pop(self._key, None)
                    # 仅当没有其他等待者时才从表中移除，避免删掉别人等待的锁对象
                    current_lock = self._manager._locks.get(self._key)
                    if current_lock is self._lock and not self._lock.locked():
                        self._manager._locks.pop(self._key, None)
                else:
                    self._manager._refs[self._key] = new_refs


_code_lock_manager = _KeyedLockManager(_code_locks, _code_lock_refs, _code_locks_guard)
_team_lock_manager = _KeyedLockManager(_team_locks, _team_lock_refs, _team_locks_guard)


class RedeemFlowService:
    """兑换流程场景服务类"""

    def __init__(self):
        """初始化兑换流程服务"""
        from app.services.chatgpt import chatgpt_service
        self.redemption_service = RedemptionService()
        self.warranty_service = warranty_service
        self.team_service = TeamService()
        self.chatgpt_service = chatgpt_service

    async def verify_code_and_get_teams(
        self,
        code: str,
        db_session: AsyncSession
    ) -> Dict[str, Any]:
        """
        验证兑换码并返回可用 Team 列表
        针对 aiosqlite 进行优化，避免 greenlet_spawn 报错
        """
        try:
            # 1. 验证兑换码
            validate_result = await self.redemption_service.validate_code(code, db_session)

            if not validate_result["success"]:
                return {
                    "success": False,
                    "valid": False,
                    "reason": None,
                    "teams": [],
                    "error": validate_result["error"]
                }

            # 如果是已经标记为过期了
            if not validate_result["valid"] and validate_result.get("reason") == "兑换码已过期 (超过首次兑换截止时间)":
                try:
                    await db_session.commit()
                except Exception:
                    pass

            if not validate_result["valid"]:
                return {
                    "success": True,
                    "valid": False,
                    "reason": validate_result["reason"],
                    "teams": [],
                    "error": None
                }

            # 2. 获取可用 Team 列表
            code_meta = validate_result.get("redemption_code") or {}
            pool_type = code_meta.get("pool_type", "normal")
            teams: List[Dict[str, Any]] = []
            if code_meta.get("virtual_welfare_code"):
                bound_team_id = int(code_meta.get("team_id") or 0)
                if bound_team_id <= 0:
                    return {
                        "success": True,
                        "valid": False,
                        "reason": "福利通用兑换码未绑定有效 Team，请联系管理员重新生成",
                        "teams": [],
                        "error": None
                    }

                team_result = await self.team_service.get_team_by_id(bound_team_id, db_session)
                if not team_result.get("success"):
                    return {
                        "success": True,
                        "valid": False,
                        "reason": "福利通用兑换码绑定的 Team 不存在，请联系管理员重新生成",
                        "teams": [],
                        "error": None
                    }

                bound_team = team_result.get("team") or {}
                if (
                    bound_team.get("status") != "active"
                    or int(bound_team.get("current_members") or 0) >= int(bound_team.get("max_members") or 0)
                ):
                    return {
                        "success": True,
                        "valid": False,
                        "reason": "福利通用兑换码绑定的 Team 当前不可用，请联系管理员重新生成",
                        "teams": [],
                        "error": None
                    }

                teams = [{
                    "id": bound_team["id"],
                    "team_name": bound_team.get("team_name"),
                    "current_members": bound_team.get("current_members"),
                    "max_members": bound_team.get("max_members"),
                    "expires_at": bound_team.get("expires_at"),
                    "subscription_plan": bound_team.get("subscription_plan"),
                }]
            else:
                teams_result = await self.team_service.get_available_teams(
                    db_session,
                    pool_type=pool_type,
                )

                if not teams_result["success"]:
                    return {
                        "success": False,
                        "valid": True,
                        "reason": "兑换码有效",
                        "teams": [],
                        "error": teams_result["error"]
                    }
                teams = teams_result["teams"]

            logger.info(f"验证兑换码成功: {code}, 可用 Team 数量: {len(teams)}")

            return {
                "success": True,
                "valid": True,
                "reason": "兑换码有效",
                "teams": teams,
                "error": None
            }

        except Exception as e:
            logger.error(f"验证兑换码并获取 Team 列表失败: {e}")
            logger.error(traceback.format_exc())
            return {
                "success": False,
                "valid": False,
                "reason": None,
                "teams": [],
                "error": f"验证失败: {str(e)}"
            }

    async def select_team_auto(
        self,
        db_session: AsyncSession,
        email: Optional[str] = None,
        exclude_team_ids: Optional[List[int]] = None,
        pool_type: str = "normal",
    ) -> Dict[str, Any]:
        """
        自动选择一个可用的 Team。
        如果提供邮箱，优先使用本地 Team-邮箱映射表排除该邮箱已占用的 Team。
        """
        try:
            excluded_ids = set(exclude_team_ids or [])
            mapped_team_ids = set()
            if email:
                mapped_team_ids = set(
                    await self.team_service.get_active_team_ids_for_email(
                        email,
                        db_session,
                        pool_type=pool_type
                    )
                )
                excluded_ids.update(mapped_team_ids)

            # 查找所有 active 且未满的 Team
            conditions = [
                Team.status == "active",
                Team.current_members < Team.max_members,
                Team.pool_type == pool_type,
                or_(Team.expires_at.is_(None), Team.expires_at >= get_now()),
            ]
            stmt = select(Team).where(*conditions)

            if excluded_ids:
                stmt = stmt.where(Team.id.not_in(sorted(excluded_ids)))

            # 按 Team ID 从小到大顺序分配：当前 Team 满员后再轮到下一个 Team
            stmt = stmt.order_by(Team.id.asc())

            result = await db_session.execute(stmt)
            team = result.scalars().first()

            if not team:
                reason = "没有可用的 Team"
                if mapped_team_ids:
                    reason = "没有新的可用 Team；您已加入所有当前有席位的 Team，当前兑换码不会被消耗"
                elif exclude_team_ids:
                    reason = "您已加入所有可用 Team"
                return {
                    "success": False,
                    "team_id": None,
                    "error": reason
                }

            logger.info(f"自动选择 Team: {team.id}")
            return {
                "success": True,
                "team_id": team.id,
                "error": None
            }

        except Exception as e:
            logger.error(f"自动选择 Team 失败: {e}")
            return {
                "success": False,
                "team_id": None,
                "error": f"自动选择 Team 失败: {str(e)}"
            }

    @staticmethod
    def _confirmed_invite_recovery_key(email: str, code: str) -> str:
        identity = json.dumps([email, code], ensure_ascii=False).encode("utf-8")
        return "redemption_recovery_" + hashlib.sha256(identity).hexdigest()

    @staticmethod
    def _pending_invite_result() -> Dict[str, Any]:
        return {
            "success": False,
            "error": "邀请结果尚未确认，已保留席位并暂停该码兑换。请稍后使用原邮箱和兑换码重试核对，或联系管理员；系统不会重复发送邀请。",
        }

    async def _settle_interrupted_attempt(
        self, db_session: AsyncSession, operation_id: str, preserve: bool
    ) -> None:
        """独立事务清理未发送占位，或保留可能已发送的操作。调用方已回滚原事务。"""
        factory = async_sessionmaker(db_session.bind, expire_on_commit=False, autoflush=False)
        async with factory() as session:
            pending = await session.get(RedemptionAttempt, operation_id)
            if pending is None:
                return  # 预留未提交，或最终事务已经提交，均不可再减人数。
            if preserve:
                if pending.status != "confirmed":
                    pending.status = "unknown"
            else:
                await self.team_service.release_reserved_seat(
                    pending.team_id, session, pool_type=pending.pool_type, operation_id=operation_id
                )
                await session.delete(pending)
            await session.commit()

    async def _reconcile_pending_invite(
        self, db_session: AsyncSession, pending: RedemptionAttempt, email: str
    ) -> Dict[str, Any]:
        """重试只查询远端。空列表不证明邀请未发送，不能释放或重发。"""
        if pending.email != email or pending.status == "confirmed":
            return self._pending_invite_result()
        details = dict(
            email=pending.email, code=pending.code, team_id=pending.team_id,
            pool_type=pending.pool_type, is_virtual_welfare_code=pending.is_virtual_welfare_code,
            baseline_record_count=pending.baseline_record_count, operation_id=pending.id,
        )
        try:
            async with _team_lock_manager.acquire(details["team_id"]):
                await db_session.rollback()
                team = await db_session.get(Team, details["team_id"])
                if team is None:
                    return self._pending_invite_result()
                account_id, identifier = team.account_id, team.email
                token = await self.team_service.ensure_access_token(team, db_session)
                if not token:
                    return self._pending_invite_result()
                members = await self.chatgpt_service.get_members(
                    token, account_id, db_session, identifier=identifier, team_id=details["team_id"]
                )
                found = bool(members.get("success")) and any(
                    self.team_service._normalize_member_email(member.get("email")) == email
                    for member in members.get("members", [])
                )
                if not found:
                    invites = await self.chatgpt_service.get_invites(
                        token, account_id, db_session, identifier=identifier, team_id=details["team_id"]
                    )
                    if invites.get("success"):
                        found = any(
                            item.get("email_address") == email
                            for item in self.team_service._filter_pending_invites(invites.get("items", []))
                        )
                if not found:
                    return self._pending_invite_result()
                result = await self._persist_confirmed_invite_with_recovery(db_session=db_session, **details)
                if result.get("success"):
                    return {
                        "success": True, "message": "已核对此前邀请，兑换成功，请查收邀请邮件。",
                        "team_info": result["team_info"],
                    }
                return result
        except Exception:
            logger.exception("核对未完成邀请失败，保留占位")
            await db_session.rollback()
            return self._pending_invite_result()

    @staticmethod
    def _confirmed_invite_team_info(team: Team) -> Dict[str, Any]:
        """提取成功响应所需字段，避免把重试 session 中的 ORM 对象带出作用域。"""
        return {
            "id": team.id,
            "team_name": team.team_name,
            "email": team.email,
            "expires_at": team.expires_at.isoformat() if team.expires_at else None,
        }

    async def _apply_confirmed_code_usage(
        self,
        *,
        db_session: AsyncSession,
        redemption_code: RedemptionCode,
        code: str,
        email: str,
        team_id: int,
    ) -> None:
        """把普通/质保码绑定到已确认的远端邀请，保持原有质保窗口语义。"""
        warranty_expiration_mode = None
        if redemption_code.has_warranty:
            warranty_expiration_mode = await settings_service.get_warranty_expiration_mode(db_session)

        previous_used_at = redemption_code.used_at
        current_use_time = get_now()
        redemption_code.status = "used"
        redemption_code.used_by_email = email
        redemption_code.used_team_id = team_id
        should_refresh_warranty_window = bool(
            redemption_code.has_warranty and (
                previous_used_at is None
                or warranty_expiration_mode == WARRANTY_EXPIRATION_MODE_REFRESH_ON_REDEEM
            )
        )

        if (not redemption_code.has_warranty) or should_refresh_warranty_window:
            redemption_code.used_at = current_use_time
        if not redemption_code.has_warranty:
            return

        extension_days = max(int(getattr(redemption_code, "extension_days", 0) or 0), 0)
        days = (redemption_code.warranty_days or 30) + extension_days
        if should_refresh_warranty_window:
            redemption_code.warranty_expires_at = current_use_time + timedelta(days=days)
            redemption_code.extension_days = 0
        elif not redemption_code.warranty_expires_at:
            base_time = previous_used_at or current_use_time
            first_use_result = await db_session.execute(
                select(func.min(RedemptionRecord.redeemed_at))
                .where(RedemptionRecord.code == code)
            )
            first_use_time = first_use_result.scalar()
            if first_use_time:
                base_time = first_use_time
            redemption_code.warranty_expires_at = base_time + timedelta(days=days)

    async def _persist_confirmed_invite_once(
        self,
        *,
        db_session: AsyncSession,
        email: str,
        code: str,
        team_id: int,
        pool_type: str,
        is_virtual_welfare_code: bool,
        baseline_record_count: int,
        operation_id: str,
    ) -> Dict[str, Any]:
        """原子保存已确认发送的远端邀请；匹配记录是事务已落库的幂等标记。"""
        if not db_session.in_transaction():
            await db_session.begin()

        existing_result = await db_session.execute(
            select(RedemptionRecord)
            .where(
                RedemptionRecord.email == email,
                RedemptionRecord.code == code,
                RedemptionRecord.team_id == team_id,
            )
            .order_by(RedemptionRecord.id.asc())
            .with_for_update()
        )
        matching_records = existing_result.scalars().all()

        team_result = await db_session.execute(
            select(Team)
            .where(Team.id == team_id, Team.pool_type == pool_type)
            .with_for_update()
        )
        target_team = team_result.scalar_one_or_none()
        if not target_team:
            raise RuntimeError(f"已发送邀请对应的 Team {team_id} 不存在或兑换池不匹配")

        if len(matching_records) > baseline_record_count:
            welfare_used_value = None
            if is_virtual_welfare_code:
                used_result = await db_session.execute(
                    select(Setting).where(Setting.key == "welfare_common_code_used_count")
                )
                used_setting = used_result.scalar_one_or_none()
                welfare_used_value = used_setting.value if used_setting else None

            # 已有记录意味着整笔最终事务已经提交；只读确认不需要再次 commit，
            # 从而也不会重复更新福利次数、质保窗口或 Team 映射。
            team_info = self._confirmed_invite_team_info(target_team)
            await db_session.rollback()
            return {
                "success": True,
                "already_committed": True,
                "team_info": team_info,
                "welfare_used_value": welfare_used_value,
            }

        rc = None
        if not is_virtual_welfare_code:
            code_result = await db_session.execute(
                select(RedemptionCode)
                .where(RedemptionCode.code == code)
                .with_for_update()
            )
            rc = code_result.scalar_one_or_none()
            if not rc:
                raise RuntimeError("已发送邀请对应的兑换码不存在")

        if rc and (not rc.reusable_by_seat):
            await self._apply_confirmed_code_usage(
                db_session=db_session,
                redemption_code=rc,
                code=code,
                email=email,
                team_id=team_id,
            )

        used_setting = None
        if is_virtual_welfare_code:
            current_welfare_code = (await settings_service.get_setting(
                db_session,
                "welfare_common_code",
                "",
                use_cache=False,
            ) or "").strip()
            if not current_welfare_code or current_welfare_code != code:
                raise RuntimeError("兑换码已失效；远端邀请已发送，无法自动撤销")

            bound_team_id_raw = await settings_service.get_setting(
                db_session,
                "welfare_common_code_team_id",
                "0",
                use_cache=False,
            )
            try:
                current_bound_team_id = int(str(bound_team_id_raw or "0").strip() or 0)
            except Exception:
                current_bound_team_id = 0
            if current_bound_team_id <= 0 or current_bound_team_id != team_id:
                raise RuntimeError("福利通用兑换码绑定 Team 已变化；远端邀请已发送，无法自动撤销")

            configured_limit_raw = await settings_service.get_setting(
                db_session,
                "welfare_common_code_limit",
                "0",
                use_cache=False,
            )
            try:
                configured_limit = int(str(configured_limit_raw or "0").strip() or 0)
            except Exception:
                configured_limit = 0

            setting_result = await db_session.execute(
                select(Setting)
                .where(Setting.key == "welfare_common_code_used_count")
                .with_for_update()
            )
            used_setting = setting_result.scalar_one_or_none()

            if used_setting:
                try:
                    current_used = int((used_setting.value or "0").strip() or 0)
                except Exception:
                    current_used = 0
            else:
                current_used = 0
                used_setting = Setting(
                    key="welfare_common_code_used_count",
                    value="0",
                    description="福利通用兑换码已使用次数",
                )
                db_session.add(used_setting)

            if configured_limit > 0 and current_used >= configured_limit:
                raise RuntimeError("兑换码次数已用完；远端邀请已发送，无法自动撤销")

            used_setting.value = str(current_used + 1)
            await self.redemption_service.ensure_virtual_welfare_shadow_code(db_session, code)

        record = RedemptionRecord(
            email=email,
            code=code,
            team_id=team_id,
            account_id=target_team.account_id,
            is_warranty_redemption=bool(rc and rc.has_warranty and (not rc.reusable_by_seat)),
        )
        db_session.add(record)

        await self.team_service.upsert_team_email_mapping(
            team_id,
            email,
            status="invited",
            db_session=db_session,
            source="redeem",
        )
        await db_session.execute(delete(RedemptionAttempt).where(RedemptionAttempt.id == operation_id))
        await db_session.commit()
        return {
            "success": True,
            "already_committed": False,
            "team_info": self._confirmed_invite_team_info(target_team),
            "welfare_used_value": used_setting.value if used_setting is not None else None,
        }

    async def _persist_confirmed_invite_with_recovery(
        self,
        *,
        db_session: AsyncSession,
        email: str,
        code: str,
        team_id: int,
        pool_type: str,
        is_virtual_welfare_code: bool,
        baseline_record_count: int,
        operation_id: str,
        max_attempts: int = 3,
    ) -> Dict[str, Any]:
        """对远端已成功的邀请做有界本地恢复，后续尝试绝不再次调用远端。"""
        retry_factory = None
        if db_session.bind is not None:
            retry_factory = async_sessionmaker(
                db_session.bind,
                class_=AsyncSession,
                expire_on_commit=False,
                autoflush=False,
            )

        last_error = "未知数据库错误"
        for persist_attempt in range(max_attempts):
            retry_session = db_session
            owns_retry_session = False
            if persist_attempt > 0:
                if retry_factory is None:
                    break
                retry_session = retry_factory()
                owns_retry_session = True

            try:
                result = await self._persist_confirmed_invite_once(
                    db_session=retry_session,
                    email=email,
                    code=code,
                    team_id=team_id,
                    pool_type=pool_type,
                    is_virtual_welfare_code=is_virtual_welfare_code,
                    baseline_record_count=baseline_record_count,
                    operation_id=operation_id,
                )
                if result.get("welfare_used_value") is not None:
                    settings_service._cache["welfare_common_code_used_count"] = result["welfare_used_value"]
                if retry_session is not db_session:
                    db_session.expire_all()
                return result
            except Exception as exc:
                last_error = str(exc)
                logger.warning(
                    "已确认邀请的本地落库失败，准备有界恢复 (%s/%s, code=%s, email=%s, team_id=%s): %s",
                    persist_attempt + 1,
                    max_attempts,
                    code,
                    email,
                    team_id,
                    last_error,
                )
                try:
                    if retry_session.in_transaction():
                        await retry_session.rollback()
                except Exception:
                    logger.exception("清理邀请落库失败事务时发生异常")
            finally:
                if owns_retry_session:
                    try:
                        await retry_session.close()
                    except Exception:
                        logger.exception("关闭邀请恢复会话失败")

            if persist_attempt < max_attempts - 1:
                await asyncio.sleep(0.2 * (persist_attempt + 1))

        compensation_saved = await self._save_confirmed_invite_compensation(
            db_session=db_session,
            email=email,
            code=code,
            team_id=team_id,
            pool_type=pool_type,
            is_virtual_welfare_code=is_virtual_welfare_code,
            baseline_record_count=baseline_record_count,
            operation_id=operation_id,
        )
        logger.critical(
            "远端邀请已确认但本地记录永久落库失败，保留已预留席位待人工核对 "
            "(code=%s, email=%s, team_id=%s, compensation_saved=%s): %s",
            code,
            email,
            team_id,
            compensation_saved,
            last_error,
        )
        return {
            "success": False,
            "error": (
                f"邀请已确认发送，但本地兑换记录保存失败；Team {team_id} 的席位已保留。"
                + ("系统已记录待人工核对状态。" if compensation_saved else "")
                + "请勿重复兑换，并联系管理员人工核对。"
            ),
            "detail": last_error,
            "compensation_saved": compensation_saved,
        }

    async def _save_confirmed_invite_compensation(
        self,
        *,
        db_session: AsyncSession,
        email: str,
        code: str,
        team_id: int,
        pool_type: str,
        is_virtual_welfare_code: bool,
        baseline_record_count: int,
        operation_id: str,
    ) -> bool:
        """最终事务永久失败时，尽力保存最小保守状态，阻止普通码再次分配。"""
        if db_session.bind is None:
            return False

        compensation_factory = async_sessionmaker(
            db_session.bind,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )
        async with compensation_factory() as compensation_session:
            try:
                # 提交成功但客户端收到了异常时，不重复消费码或福利次数。
                record_count = await compensation_session.scalar(
                    select(func.count(RedemptionRecord.id)).where(
                        RedemptionRecord.email == email,
                        RedemptionRecord.code == code,
                        RedemptionRecord.team_id == team_id,
                    )
                )
                marker_key = self._confirmed_invite_recovery_key(email, code)
                marker = await compensation_session.scalar(select(Setting).where(Setting.key == marker_key))
                if int(record_count or 0) > baseline_record_count or marker is not None:
                    await compensation_session.rollback()
                    return True

                team_result = await compensation_session.execute(
                    select(Team)
                    .where(Team.id == team_id, Team.pool_type == pool_type)
                    .with_for_update()
                )
                if not team_result.scalar_one_or_none():
                    await compensation_session.rollback()
                    return False

                if not is_virtual_welfare_code:
                    code_result = await compensation_session.execute(
                        select(RedemptionCode)
                        .where(RedemptionCode.code == code)
                        .with_for_update()
                    )
                    redemption_code = code_result.scalar_one_or_none()
                    if redemption_code and not redemption_code.reusable_by_seat:
                        await self._apply_confirmed_code_usage(
                            db_session=compensation_session,
                            redemption_code=redemption_code,
                            code=code,
                            email=email,
                            team_id=team_id,
                        )

                used_setting = None
                if is_virtual_welfare_code:
                    current_code = await settings_service.get_setting(
                        compensation_session, "welfare_common_code", "", use_cache=False
                    )
                    # 已轮换的码不能消耗新码的额度；旧邀请仍写入核对标记。
                    if (current_code or "").strip() == code:
                        used_setting = await compensation_session.scalar(
                            select(Setting).where(Setting.key == "welfare_common_code_used_count").with_for_update()
                        )
                        if used_setting is None:
                            used_setting = Setting(key="welfare_common_code_used_count", value="0",
                                                   description="福利通用兑换码已使用次数")
                            compensation_session.add(used_setting)
                        try:
                            current_used = max(int(used_setting.value or "0"), 0)
                        except (TypeError, ValueError):
                            current_used = 0
                        used_setting.value = str(current_used + 1)

                compensation_session.add(Setting(
                    key=marker_key,
                    value=json.dumps({
                        "status": "pending_reconciliation", "email": email, "code": code,
                        "team_id": team_id, "pool_type": pool_type,
                        "operation_id": operation_id,
                        "confirmed_at": get_now().isoformat(),
                    }, ensure_ascii=False),
                    description="远端邀请已成功，本地兑换记录待人工核对",
                ))

                await self.team_service.upsert_team_email_mapping(
                    team_id,
                    email,
                    status="invited",
                    db_session=compensation_session,
                    source="redeem",
                )
                await compensation_session.execute(
                    update(RedemptionAttempt).where(RedemptionAttempt.id == operation_id)
                    .values(status="confirmed")
                )
                await compensation_session.commit()
                if used_setting is not None:
                    settings_service._cache["welfare_common_code_used_count"] = used_setting.value
                db_session.expire_all()
                return True
            except Exception:
                if compensation_session.in_transaction():
                    await compensation_session.rollback()
                logger.exception(
                    "保存已确认邀请的最小补偿状态失败 (code=%s, email=%s, team_id=%s)",
                    code,
                    email,
                    team_id,
                )
                return False

    async def redeem_and_join_team(
        self,
        email: str,
        code: str,
        team_id: Optional[int],
        db_session: AsyncSession
    ) -> Dict[str, Any]:
        """
        完整的兑换流程 (带事务和并发控制)
        """
        # 入口处一次性归一化 email，确保 RedemptionRecord / used_by_email
        # 与 TeamEmailMapping、validate_warranty_reuse 的判定基准一致，
        # 避免大小写或前后空格差异导致同一用户的质保被错误吞掉。
        normalized_email = self.team_service._normalize_member_email(email)
        if not normalized_email:
            return {"success": False, "error": "邮箱不能为空"}
        email = normalized_email

        last_error = "未知错误"
        max_retries = 5
        current_target_team_id = team_id
        core_success = False
        success_result = None
        team_id_final = None
        selected_team_locked = team_id is not None
        excluded_team_ids: Set[int] = set()

        # 针对 code 加锁，防止同一个码并发进入兑换
        async with _code_lock_manager.acquire(code):
            for attempt in range(max_retries):
                logger.info(f"兑换尝试 {attempt + 1}/{max_retries} (Code: {code}, Email: {email})")
                seat_reserved = False
                remote_invite_confirmed = False
                invite_started = False
                invite_result_unknown = False
                operation_id = uuid.uuid4().hex
                baseline_record_count = 0

                try:
                    pending_recovery = await db_session.scalar(
                        select(Setting.value).where(
                            Setting.key == self._confirmed_invite_recovery_key(email, code)
                        )
                    )
                    if pending_recovery is not None:
                        return {
                            "success": False,
                            "error": "此前邀请已确认发送，本地兑换记录待人工核对。请勿重复兑换，并联系管理员。",
                        }

                    pending_attempt = await db_session.scalar(
                        select(RedemptionAttempt).where(RedemptionAttempt.code == code)
                    )
                    if pending_attempt is not None:
                        return await self._reconcile_pending_invite(db_session, pending_attempt, email)

                    validate_result = await self.redemption_service.validate_code(code, db_session)
                    if not validate_result.get("success"):
                        return {"success": False, "error": validate_result.get("error") or "兑换码校验失败"}
                    if not validate_result.get("valid"):
                        return {"success": False, "error": validate_result.get("reason") or "兑换码无效"}
                    code_meta = validate_result.get("redemption_code") or {}
                    pool_type = code_meta.get("pool_type", "normal")
                    is_virtual_welfare_code = bool(code_meta.get("virtual_welfare_code"))
                    bound_welfare_team_id = int(code_meta.get("team_id") or 0) if is_virtual_welfare_code else 0

                    if is_virtual_welfare_code and bound_welfare_team_id <= 0:
                        return {"success": False, "error": "福利通用兑换码未绑定有效 Team，请联系管理员重新生成"}

                    if selected_team_locked:
                        existing_team_ids = set(
                            await self.team_service.get_active_team_ids_for_email(
                                email,
                                db_session,
                                pool_type=pool_type
                            )
                        )
                        if team_id in existing_team_ids:
                            return {
                                "success": False,
                                "error": (
                                    f"您已在 Team {team_id} 中，当前兑换码不会被消耗。"
                                    "如需新的工作空间，请选择其他 Team。"
                                )
                            }

                    # 确定目标 Team (初选)
                    if is_virtual_welfare_code:
                        if selected_team_locked and current_target_team_id != bound_welfare_team_id:
                            return {"success": False, "error": "当前福利通用兑换码仅可兑换到其绑定的 Team"}
                        team_id_final = bound_welfare_team_id
                        current_target_team_id = bound_welfare_team_id
                    else:
                        team_id_final = current_target_team_id
                        if not team_id_final:
                            select_res = await self.select_team_auto(
                                db_session,
                                email=email,
                                exclude_team_ids=sorted(excluded_team_ids) if excluded_team_ids else None,
                                pool_type=pool_type,
                            )
                            if not select_res["success"]:
                                return {"success": False, "error": select_res["error"]}
                            team_id_final = select_res["team_id"]
                            current_target_team_id = team_id_final

                    # 使用 Team 锁序列化对该账户的操作，防止并发冲突
                    async with _team_lock_manager.acquire(team_id_final):
                        logger.info(f"锁定 Team {team_id_final} 执行核心兑换步骤 (尝试 {attempt+1})")

                        # 重置 Session 状态，确保没有残留事务（应对上一轮迭代可能的失败）
                        if db_session.in_transaction():
                            await db_session.rollback()
                        elif db_session.is_active:
                            await db_session.rollback()

                        # 2. 核心校验 (开启短事务)
                        if not db_session.in_transaction():
                            await db_session.begin()

                        try:
                            # 1. 验证和锁定码（福利通用码不在 redemption_codes 表落库）
                            rc = None
                            if not is_virtual_welfare_code:
                                stmt = select(RedemptionCode).where(RedemptionCode.code == code).with_for_update()
                                res = await db_session.execute(stmt)
                                rc = res.scalar_one_or_none()

                                if not rc:
                                    await db_session.rollback()
                                    return {"success": False, "error": "兑换码不存在"}

                                if not rc.reusable_by_seat:
                                    if rc.status not in ["unused", "warranty_active"]:
                                        if rc.status == "used":
                                            warranty_check = await self.warranty_service.validate_warranty_reuse(
                                                db_session, code, email
                                            )
                                            if not warranty_check.get("can_reuse"):
                                                await db_session.rollback()
                                                return {"success": False, "error": warranty_check.get("reason") or "兑换码已使用"}
                                        else:
                                            await db_session.rollback()
                                            return {"success": False, "error": f"兑换码状态无效: {rc.status}"}

                            # 在远端调用前记录幂等基线，历史兑换记录不代表本次已提交。
                            baseline_record_count = int(await db_session.scalar(
                                select(func.count(RedemptionRecord.id)).where(
                                    RedemptionRecord.email == email,
                                    RedemptionRecord.code == code,
                                    RedemptionRecord.team_id == team_id_final,
                                )
                            ) or 0)

                            # 2. 以数据库原子更新的方式预留席位，避免多实例并发时超拉
                            reserve_result = await self.team_service.reserve_seat_if_available(
                                team_id=team_id_final,
                                db_session=db_session,
                                pool_type=pool_type,
                            )
                            if not reserve_result["success"]:
                                raise Exception(reserve_result["error"])
                            target_team = reserve_result["team"]
                            seat_reserved = True

                            # 提取必要信息后立即提交，释放 DB 锁以进行耗时的 API 调用
                            account_id_to_use = target_team.account_id
                            team_email_to_use = target_team.email
                            db_session.add(RedemptionAttempt(
                                id=operation_id, code=code, email=email, team_id=team_id_final,
                                pool_type=pool_type, is_virtual_welfare_code=is_virtual_welfare_code,
                                baseline_record_count=baseline_record_count,
                                minimum_members=target_team.current_members, status="sending",
                            ))
                            await db_session.commit()
                        except Exception as e:
                            if db_session.in_transaction():
                                await db_session.rollback()
                            raise e

                        # 3. 执行 API 邀请 (耗时操作，放事务外)
                        # 必须重新加载 target_team
                        res = await db_session.execute(select(Team).where(Team.id == team_id_final))
                        target_team = res.scalar_one_or_none()

                        access_token = await self.team_service.ensure_access_token(target_team, db_session)
                        if not access_token:
                            cooldown = getattr(target_team, "_upstream_temporary_error", None) or self.chatgpt_service.get_account_cooldown(team_email_to_use)
                            if cooldown:
                                await db_session.rollback()
                                await self._settle_interrupted_attempt(db_session, operation_id, preserve=False)
                                seat_reserved = False
                                return cooldown
                            raise Exception("获取 Team 访问权限失败，账户状态异常")

                        invite_started = True
                        invite_result_unknown = True  # 异常/取消发生在返回前时，结果必须按未知处理。
                        invite_res = await self.chatgpt_service.send_invite(
                            access_token, account_id_to_use, email, db_session,
                            identifier=team_email_to_use, team_id=team_id_final
                        )

                        invite_result_unknown = bool(invite_res.get("outcome_unknown"))
                        if invite_result_unknown:
                            await db_session.rollback()
                            await self._settle_interrupted_attempt(db_session, operation_id, preserve=True)
                            return self._pending_invite_result()

                        invite_data = invite_res.get("data") or {}
                        remote_invite_confirmed = bool(invite_res.get("success")) and not (
                            "account_invites" in invite_data and not invite_data.get("account_invites")
                        )
                        if remote_invite_confirmed:
                            # 必须先标记远端终态，再进行任何可能失败的本地操作。
                            seat_reserved = False

                        # 4. 后置处理与状态持久化 (第二次短事务)
                        if not db_session.in_transaction():
                            await db_session.begin()

                        try:
                            # 成功响应由恢复事务重新载入；失败响应沿用原补偿流程。
                            if not remote_invite_confirmed:
                                # 明确拒绝时，与席位释放在同一事务删除占位，避免重试再次释放。
                                await self.team_service.release_reserved_seat(
                                    team_id_final, db_session, pool_type=pool_type, operation_id=operation_id
                                )
                                seat_reserved = False
                                await db_session.execute(delete(RedemptionAttempt).where(RedemptionAttempt.id == operation_id))
                                res = await db_session.execute(
                                    select(Team).where(Team.id == team_id_final, Team.pool_type == pool_type)
                                    .with_for_update().execution_options(populate_existing=True)
                                )
                                target_team = res.scalar_one_or_none()

                            if not invite_res["success"]:
                                if invite_res.get("temporary"):
                                    # 已明确未发送/被拒绝时，提交席位释放并停止本轮兑换。
                                    # 结果不明的 POST 已在上方保留占位，不会到达这里。
                                    await db_session.commit()
                                    return {"success": False, "error": invite_res.get("error", "上游暂时不可用，请稍后重试"),
                                            "error_code": invite_res.get("error_code"), "temporary": True,
                                            "retry_after": invite_res.get("retry_after")}
                                err = invite_res.get("error", "邀请失败")
                                err_str = str(err).lower()

                                if any(kw in err_str for kw in ALREADY_IN_TEAM_KEYWORDS):
                                    logger.info(f"用户 {email} 已经在 Team {team_id_final} 中，本次兑不消耗兑换码")

                                    if target_team.current_members >= target_team.max_members:
                                        target_team.status = "full"
                                    elif target_team.expires_at and target_team.expires_at < get_now():
                                        target_team.status = "expired"
                                    else:
                                        target_team.status = "active"

                                    await self.team_service.upsert_team_email_mapping(
                                        team_id_final,
                                        email,
                                        status="joined",
                                        db_session=db_session,
                                        source="api"
                                    )
                                    await db_session.commit()

                                    message = (
                                        f"您已在 Team {team_id_final} 中，当前兑换码不会被消耗。"
                                        "如需新的工作空间，请选择其他 Team。"
                                    )

                                    if selected_team_locked:
                                        return {"success": False, "error": message}

                                    excluded_team_ids.add(team_id_final)
                                    current_target_team_id = None
                                    raise Exception(
                                        f"该邮箱已在 Team {team_id_final} 中，自动切换其他 Team"
                                    )

                                else:
                                    if any(kw in err_str for kw in ["maximum number of seats", "full", "no seats"]):
                                        if target_team.current_members >= target_team.max_members:
                                            target_team.status = "full"
                                        elif target_team.expires_at and target_team.expires_at < get_now():
                                            target_team.status = "expired"
                                        else:
                                            target_team.status = "active"
                                        await db_session.commit()
                                        raise Exception(f"该 Team 席位已满 (API Error: {err})")

                                    if target_team.current_members >= target_team.max_members:
                                        target_team.status = "full"
                                    elif target_team.expires_at and target_team.expires_at < get_now():
                                        target_team.status = "expired"
                                    else:
                                        target_team.status = "active"

                                    await self.team_service._handle_api_error(
                                        {
                                            "success": False,
                                            "error": err,
                                            "error_code": invite_res.get("error_code"),
                                        },
                                        target_team,
                                        db_session,
                                    )

                                    if db_session.in_transaction():
                                        await db_session.commit()

                                    if target_team.status in {"banned", "expired", "error"}:
                                        unavailable_msg = (
                                            f"Team {team_id_final} 登录状态已失效({target_team.status})，"
                                            "请刷新后重试或选择其他 Team"
                                        )
                                        if selected_team_locked:
                                            return {"success": False, "error": unavailable_msg}

                                        excluded_team_ids.add(team_id_final)
                                        current_target_team_id = None
                                        raise Exception(
                                            f"Team {team_id_final} 状态已更新为 {target_team.status}，自动切换其他 Team"
                                        )

                                    raise Exception(err)

                            if "account_invites" in invite_data and not invite_data.get("account_invites"):
                                if target_team.current_members >= target_team.max_members:
                                    target_team.status = "full"
                                elif target_team.expires_at and target_team.expires_at < get_now():
                                    target_team.status = "expired"
                                else:
                                    target_team.status = "active"
                                await db_session.commit()
                                raise Exception("Team账号受限: 官方拦截下发(响应空列表)，请检查账单/风控状态")

                            # 远端已明确确认邀请成功。从这里开始只允许有界重试本地最终事务，
                            # 绝不能回到外层再次占位、选 Team 或发送邀请。
                            persist_result = await self._persist_confirmed_invite_with_recovery(
                                db_session=db_session,
                                email=email,
                                code=code,
                                team_id=team_id_final,
                                pool_type=pool_type,
                                is_virtual_welfare_code=is_virtual_welfare_code,
                                baseline_record_count=baseline_record_count,
                                operation_id=operation_id,
                            )

                            # 无论最终事务是否能落库，远端邀请都已经实际占用了这个席位，
                            # 因此禁止外层补偿逻辑释放或重新分配它。
                            seat_reserved = False
                            if not persist_result.get("success"):
                                return {
                                    "success": False,
                                    "error": persist_result.get("error")
                                    or "邀请已确认发送，但本地兑换记录保存失败，请联系管理员",
                                }

                            success_result = {
                                "success": True,
                                "message": "兑换成功！邀请链接已发送至您的邮箱，请及时查收。",
                                "team_info": persist_result["team_info"],
                            }
                            core_success = True
                        except Exception as e:
                            if db_session.in_transaction():
                                await db_session.rollback()
                            raise e

                    # 如果核心步骤成功，跳出重试循环
                    if core_success:
                        break

                except asyncio.CancelledError:
                    # 占位在发送前已经持久化；即使进程在这里退出也不会再自动发送。
                    try:
                        await asyncio.shield(db_session.rollback())
                        await asyncio.shield(self._settle_interrupted_attempt(
                            db_session, operation_id, preserve=invite_started
                        ))
                    except Exception:
                        logger.exception("取消兑换时清理占位失败，持久化操作需核对")
                    raise
                except Exception as e:
                    last_error = str(e)
                    logger.error(f"兑换迭代失败 ({attempt+1}): {last_error}")

                    try:
                        if db_session.in_transaction():
                            await db_session.rollback()
                    except Exception:
                        pass

                    if invite_result_unknown:
                        try:
                            await self._settle_interrupted_attempt(db_session, operation_id, preserve=True)
                        except Exception:
                            logger.exception("保存未知邀请状态失败；发送前占位仍保留")
                        return self._pending_invite_result()

                    if remote_invite_confirmed:
                        # 恢复过程本身抛错时也不可回到远端邀请重试。
                        compensation_saved = False
                        try:
                            compensation_saved = await self._save_confirmed_invite_compensation(
                                db_session=db_session, email=email, code=code,
                                team_id=team_id_final, pool_type=pool_type,
                                is_virtual_welfare_code=is_virtual_welfare_code,
                                baseline_record_count=baseline_record_count,
                                operation_id=operation_id,
                            )
                        except Exception:
                            logger.exception("已确认邀请的兜底补偿失败")
                        logger.critical(
                            "已确认邀请发生本地异常，保留席位并停止重试 "
                            "(code=%s, email=%s, team_id=%s, compensation_saved=%s): %s",
                            code, email, team_id_final, compensation_saved, last_error,
                        )
                        return {
                            "success": False,
                            "error": (
                                f"邀请已确认发送，但本地兑换记录保存失败；Team {team_id_final} 的席位已保留。"
                                + ("系统已记录待人工核对状态。" if compensation_saved else "")
                                + "请勿重复兑换，并联系管理员人工核对。"
                            ),
                        }

                    if team_id_final:
                        try:
                            await self._settle_interrupted_attempt(db_session, operation_id, preserve=False)
                        except Exception:
                            logger.exception("释放未完成占位失败，停止重试")
                            return self._pending_invite_result()

                    # 判读是否中断重试
                    if any(kw in last_error for kw in ["不存在", "已使用", "已有正在使用", "质保已过期", "当前兑换码不会被消耗"]):
                        return {"success": False, "error": last_error}

                    # 判定是否需要永久标记为“满员”
                    if any(kw in last_error.lower() for kw in ["已满", "seats", "full"]):
                        try:
                            if not team_id:
                                from sqlalchemy import update as sqlalchemy_update
                                await db_session.execute(
                                    sqlalchemy_update(Team).where(Team.id == team_id_final).values(status="full")
                                )
                                await db_session.commit()
                            current_target_team_id = None
                        except Exception:
                            pass

                    if attempt < max_retries - 1:
                        await asyncio.sleep(1.5 * (attempt + 1))
                        continue

            if core_success:
                # 后台异步验证任务 (循环检测 3 次，确保 API 数据同步) - 移至后台以极大提高并发并防止 HTTP 超时
                asyncio.create_task(self._background_verify_sync(team_id_final, email))

                # 补货通知任务 (异步)
                asyncio.create_task(notification_service.check_and_notify_low_stock())

                return success_result
            else:
                return {
                    "success": False,
                    "error": f"兑换失败次数过多。最后报错: {last_error}"
                }

    async def _background_verify_sync(self, team_id: int, email: str):
        """
        后台异步验证并同步 (不阻塞 HTTP 请求)
        """
        async with AsyncSessionLocal() as db_session:
            try:
                is_verified = False
                for i in range(3):
                    await asyncio.sleep(5)
                    # 每次同步前确保 session 是最新的
                    sync_res = await self.team_service.sync_team_info(team_id, db_session)
                    member_emails = [m.lower() for m in sync_res.get("member_emails", [])]
                    if email.lower() in member_emails:
                        is_verified = True
                        logger.info(f"Team {team_id} [Background] 同步确认成功 (尝试第 {i+1} 次)")
                        break

                    if i < 2:
                        logger.warning(f"Team {team_id} [Background] 尚未见到成员 {email}，准备第 {i+2} 次重试...")

                if not is_verified:
                    logger.error(f"检测到“虚假成功”: Team {team_id} 兑换成功但 15s 后仍查不到成员 {email}")
                    # 在后台标记异常
                    stmt = select(Team).where(Team.id == team_id)
                    t_res = await db_session.execute(stmt)
                    target_t = t_res.scalar_one_or_none()
                    if target_t:
                        await self.team_service._handle_api_error(
                            {"success": False, "error": "兑换成功但 3 次同步均未见成员", "error_code": "ghost_success"},
                            target_t, db_session
                        )
            except Exception as e:
                logger.error(f"后台同步校验发生异常: {e}")


# 创建全局实例
redeem_flow_service = RedeemFlowService()
