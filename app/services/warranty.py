"""
质保服务
处理用户质保查询和验证
"""
import logging
import asyncio
from typing import Optional, Dict, Any, List
from datetime import datetime, timedelta
from sqlalchemy import select, and_, or_, delete, update, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models import RedemptionCode, RedemptionRecord, RenewalRequest, Setting, Team, TeamEmailMapping
from app.services.settings import (
    settings_service,
    WARRANTY_EXPIRATION_MODE_REFRESH_ON_REDEEM,
)
from app.utils.time_utils import get_now

# 自动踢人对无质保兑换码使用的默认使用期限（天）。
# 与 init_db.py / admin 设置接口的默认值保持同步。
DEFAULT_AUTO_KICK_USAGE_PERIOD_DAYS = 30
MIN_AUTO_KICK_USAGE_PERIOD_DAYS = 1
MAX_AUTO_KICK_USAGE_PERIOD_DAYS = 3650

logger = logging.getLogger(__name__)

# 全局频率限制字典: {(type, key): last_time}
# type: 'email' or 'code'
_query_rate_limit: Dict[Any, datetime] = {}
_QUERY_RATE_LIMIT_WINDOW_SECONDS = 30
_QUERY_RATE_LIMIT_MAX_ENTRIES = 10000


def _prune_query_rate_limit(now: datetime) -> None:
    """清理过期或超量的频率限制条目，避免无界内存增长。"""
    expired_keys = [
        key for key, ts in _query_rate_limit.items()
        if (now - ts).total_seconds() >= _QUERY_RATE_LIMIT_WINDOW_SECONDS
    ]
    for key in expired_keys:
        _query_rate_limit.pop(key, None)

    if len(_query_rate_limit) > _QUERY_RATE_LIMIT_MAX_ENTRIES:
        # 超额时按时间戳先进先出地裁剪
        oldest = sorted(_query_rate_limit.items(), key=lambda kv: kv[1])
        overflow = len(_query_rate_limit) - _QUERY_RATE_LIMIT_MAX_ENTRIES
        for key, _ in oldest[:overflow]:
            _query_rate_limit.pop(key, None)


class WarrantyService:
    """质保服务类"""

    def __init__(self):
        """初始化质保服务"""
        from app.services.team import TeamService
        self.team_service = TeamService()

    @staticmethod
    async def _get_fresh_setting(
        db_session: AsyncSession,
        key: str,
        default: Optional[str] = None,
    ) -> Optional[str]:
        """直接读取设置值，绕过进程缓存与 ORM identity map。"""
        result = await db_session.execute(select(Setting.value).where(Setting.key == key))
        value = result.scalar_one_or_none()
        return default if value is None else value

    @staticmethod
    def _get_total_warranty_days(redemption_code: RedemptionCode) -> int:
        """获取兑换码当前总质保天数（基础时长 + 人工续期）。"""
        base_days = int(redemption_code.warranty_days or 30)
        extension_days = max(int(getattr(redemption_code, "extension_days", 0) or 0), 0)
        return base_days + extension_days

    @staticmethod
    def _normalize_auto_kick_usage_period_days(value: Any) -> int:
        """规范化无质保兑换码的自动踢人使用期限（天）。"""
        try:
            days = int(str(value).strip())
        except (TypeError, ValueError, AttributeError):
            days = DEFAULT_AUTO_KICK_USAGE_PERIOD_DAYS
        return max(
            MIN_AUTO_KICK_USAGE_PERIOD_DAYS,
            min(MAX_AUTO_KICK_USAGE_PERIOD_DAYS, days),
        )

    async def _get_auto_kick_usage_period_days(self, db_session: AsyncSession) -> int:
        """读取并规范化无质保兑换码的自动踢人使用期限。"""
        raw_value = await settings_service.get_setting(
            db_session,
            "auto_kick_usage_period_days",
            str(DEFAULT_AUTO_KICK_USAGE_PERIOD_DAYS),
        )
        return self._normalize_auto_kick_usage_period_days(raw_value)

    def _get_total_usage_days_for_code(
        self,
        redemption_code: RedemptionCode,
        usage_period_days: int,
    ) -> int:
        """获取兑换码用于自动踢人的总使用天数。

        - 质保兑换码：仍使用 ``warranty_days``（基础质保时长）+ ``extension_days``。
        - 无质保兑换码：使用全局配置的 ``usage_period_days`` + ``extension_days``。
        """
        extension_days = max(int(getattr(redemption_code, "extension_days", 0) or 0), 0)
        if redemption_code.has_warranty:
            base_days = int(redemption_code.warranty_days or 30)
        else:
            base_days = int(usage_period_days)
        return base_days + extension_days

    async def _get_warranty_start_time(
        self,
        db_session: AsyncSession,
        redemption_code: RedemptionCode,
        reference_record: Optional[RedemptionRecord] = None,
        expiration_mode: Optional[str] = None
    ) -> Optional[datetime]:
        """根据当前模式解析质保起算时间。"""
        mode = expiration_mode or await settings_service.get_warranty_expiration_mode(db_session)

        if mode == WARRANTY_EXPIRATION_MODE_REFRESH_ON_REDEEM:
            return redemption_code.used_at or (reference_record.redeemed_at if reference_record else None)

        result = await db_session.execute(
            select(func.min(RedemptionRecord.redeemed_at))
            .where(RedemptionRecord.code == redemption_code.code)
        )
        first_redeemed_at = result.scalar()

        return first_redeemed_at or redemption_code.used_at or (reference_record.redeemed_at if reference_record else None)

    async def _resolve_warranty_expiry_date(
        self,
        db_session: AsyncSession,
        redemption_code: RedemptionCode,
        reference_record: Optional[RedemptionRecord] = None,
        expiration_mode: Optional[str] = None,
        force_recompute: bool = False,
    ) -> Optional[datetime]:
        """获取质保截止时间，必要时按当前模式动态回退计算。"""
        if not redemption_code.has_warranty:
            return None

        if redemption_code.warranty_expires_at and not force_recompute:
            return redemption_code.warranty_expires_at

        start_time = await self._get_warranty_start_time(
            db_session,
            redemption_code,
            reference_record=reference_record,
            expiration_mode=expiration_mode
        )
        if not start_time:
            return None

        days = self._get_total_warranty_days(redemption_code)
        return start_time + timedelta(days=days)

    async def _resolve_auto_kick_expiry_date(
        self,
        db_session: AsyncSession,
        redemption_code: RedemptionCode,
        reference_record: Optional[RedemptionRecord] = None,
        expiration_mode: Optional[str] = None,
        usage_period_days: Optional[int] = None,
    ) -> Optional[datetime]:
        """计算兑换码用于自动踢人的过期时间。

        - 起算时间统一沿用质保设置中选择的 ``warranty_expiration_mode``：
          first_use 时取首次兑换时间，refresh_on_redeem 时取最近一次激活时间。
        - 总使用天数：质保码=warranty_days+extension_days；
          无质保码=auto_kick_usage_period_days+extension_days。
        """
        start_time = await self._get_warranty_start_time(
            db_session,
            redemption_code,
            reference_record=reference_record,
            expiration_mode=expiration_mode,
        )
        if not start_time:
            return None

        if usage_period_days is None:
            usage_period_days = await self._get_auto_kick_usage_period_days(db_session)

        days = self._get_total_usage_days_for_code(redemption_code, usage_period_days)
        return start_time + timedelta(days=days)

    @staticmethod
    def _is_warranty_valid(redemption_code: RedemptionCode, expiry_date: Optional[datetime]) -> bool:
        """根据截止时间和码状态判断质保是否有效。"""
        if expiry_date:
            return expiry_date >= get_now()

        if redemption_code.has_warranty and redemption_code.status == "unused":
            return True

        return False

    @staticmethod
    def _remaining_warranty_days(expiry_date: Optional[datetime]) -> Optional[int]:
        """计算剩余质保天数，按自然日向上取整。"""
        if not expiry_date:
            return None
        delta = expiry_date - get_now()
        if delta.total_seconds() <= 0:
            return 0
        return max(int((delta.total_seconds() + 86399) // 86400), 0)

    async def _get_renewal_reminder_days(self, db_session: AsyncSession) -> int:
        """获取续期提醒阈值。"""
        raw_value = await settings_service.get_setting(
            db_session,
            "warranty_renewal_reminder_days",
            "7",
        )
        try:
            reminder_days = int(str(raw_value or "7").strip())
        except Exception:
            reminder_days = 7
        return max(1, min(30, reminder_days))

    async def get_pending_renewal_request_count(self, db_session: AsyncSession) -> int:
        """获取待处理续期请求数量。"""
        result = await db_session.execute(
            select(func.count(RenewalRequest.id)).where(RenewalRequest.status == "pending")
        )
        return int(result.scalar() or 0)

    async def create_renewal_request(
        self,
        db_session: AsyncSession,
        email: str,
        code: str,
        team_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """创建续期请求；若已存在 pending 请求则直接返回成功。

        强校验：
        - 兑换码必须真实存在且 has_warranty=True，普通码不参与续期；
        - 提交者必须真的用该邮箱兑换过该码（RedemptionRecord 命中），
          防止任意人凭一个公开码 + 任意邮箱刷爆管理员待办列表。
        """
        normalized_email = self.team_service._normalize_member_email(email)
        normalized_code = str(code or "").strip()
        if not normalized_email or not normalized_code:
            return {"success": False, "error": "邮箱或兑换码不能为空"}

        # 1. 校验兑换码：必须存在且为质保码
        code_result = await db_session.execute(
            select(RedemptionCode).where(RedemptionCode.code == normalized_code)
        )
        redemption_code = code_result.scalar_one_or_none()
        if not redemption_code:
            return {"success": False, "error": "兑换码不存在或已销毁"}
        if not redemption_code.has_warranty:
            return {"success": False, "error": "非质保码不支持续期申请"}

        # 2. 校验归属：必须有 (email, code) 命中的兑换记录（大小写不敏感）
        ownership_result = await db_session.execute(
            select(func.count(RedemptionRecord.id)).where(
                RedemptionRecord.code == normalized_code,
                func.lower(RedemptionRecord.email) == normalized_email,
            )
        )
        if int(ownership_result.scalar() or 0) == 0:
            return {
                "success": False,
                "error": "该邮箱未使用过此兑换码，无法申请续期",
            }

        # 3. 已有 pending 请求直接返回（幂等）
        existing_result = await db_session.execute(
            select(RenewalRequest).where(
                RenewalRequest.email == normalized_email,
                RenewalRequest.code == normalized_code,
                RenewalRequest.status == "pending",
            )
        )
        existing = existing_result.scalar_one_or_none()
        if existing:
            return {
                "success": True,
                "message": "续期请求已提交，请勿重复提交",
                "request_id": existing.id,
                "duplicated": True,
            }

        request = RenewalRequest(
            email=normalized_email,
            code=normalized_code,
            team_id=team_id,
            status="pending",
        )
        db_session.add(request)
        await db_session.commit()

        return {
            "success": True,
            "message": "已通知管理员处理续期请求",
            "request_id": request.id,
            "duplicated": False,
        }

    async def get_renewal_requests(
        self,
        db_session: AsyncSession,
        status_filter: Optional[str] = None,
    ) -> Dict[str, Any]:
        """获取续期请求列表。

        避免 N+1：先一次性把所有相关 RedemptionCode 拉出来；first_use 模式下也用一个聚合
        子查询拿到每个码的 first_redeemed_at，再在内存里按模式计算 expiry，避免每条 request
        都跑一轮 _resolve_warranty_expiry_date。
        """
        stmt = select(RenewalRequest).order_by(RenewalRequest.requested_at.desc(), RenewalRequest.id.desc())
        if status_filter:
            stmt = stmt.where(RenewalRequest.status == status_filter)

        result = await db_session.execute(stmt)
        requests = result.scalars().all()

        related_codes: List[str] = sorted({req.code for req in requests if req.code})
        codes_by_value: Dict[str, RedemptionCode] = {}
        first_redeemed_by_code: Dict[str, datetime] = {}
        expiration_mode: Optional[str] = None

        if related_codes:
            codes_result = await db_session.execute(
                select(RedemptionCode).where(RedemptionCode.code.in_(related_codes))
            )
            codes_by_value = {row.code: row for row in codes_result.scalars().all()}

            # 仅当确实存在 has_warranty 的码时才需要算 first_use 与读取 expiration_mode。
            warranty_codes = [c for c in codes_by_value.values() if c.has_warranty]
            if warranty_codes:
                expiration_mode = await settings_service.get_warranty_expiration_mode(db_session)
                first_use_result = await db_session.execute(
                    select(
                        RedemptionRecord.code,
                        func.min(RedemptionRecord.redeemed_at),
                    )
                    .where(RedemptionRecord.code.in_([c.code for c in warranty_codes]))
                    .group_by(RedemptionRecord.code)
                )
                first_redeemed_by_code = {
                    row[0]: row[1] for row in first_use_result.all() if row[1] is not None
                }

        def _expiry_for(code_obj: RedemptionCode) -> Optional[datetime]:
            if not code_obj or not code_obj.has_warranty:
                return None
            if expiration_mode == WARRANTY_EXPIRATION_MODE_REFRESH_ON_REDEEM:
                start = code_obj.used_at
            else:
                start = first_redeemed_by_code.get(code_obj.code) or code_obj.used_at
            if not start:
                return None
            base_days = int(code_obj.warranty_days or 30)
            extension_days = max(int(getattr(code_obj, "extension_days", 0) or 0), 0)
            return start + timedelta(days=base_days + extension_days)

        items: List[Dict[str, Any]] = []
        pending_count = 0

        for request in requests:
            redemption_code = codes_by_value.get(request.code)
            code_exists = redemption_code is not None
            expiry_date = _expiry_for(redemption_code) if redemption_code else None
            remaining_days = self._remaining_warranty_days(expiry_date) if expiry_date else None
            expiry_iso = expiry_date.isoformat() if expiry_date else None

            if request.status == "pending":
                pending_count += 1

            items.append({
                "id": request.id,
                "email": request.email,
                "code": request.code,
                "team_id": request.team_id,
                "status": request.status,
                "requested_at": request.requested_at.isoformat() if request.requested_at else None,
                "handled_at": request.handled_at.isoformat() if request.handled_at else None,
                "extension_days": request.extension_days,
                "admin_note": request.admin_note,
                "remaining_warranty_days": remaining_days,
                "warranty_expires_at": expiry_iso,
                "code_exists": code_exists,
            })

        return {
            "success": True,
            "requests": items,
            "pending_count": pending_count,
            "total": len(items),
        }

    async def extend_warranty_request(
        self,
        db_session: AsyncSession,
        request_id: int,
        extension_days: int,
        admin_note: Optional[str] = None,
    ) -> Dict[str, Any]:
        """处理续期请求并立即生效。

        通过条件 UPDATE 把 pending → extended，保证只有一名管理员能成功扣减；
        重复点击 / 多 worker 并发都不会重复叠加 extension_days。
        """
        if extension_days <= 0:
            return {"success": False, "error": "续期天数必须大于 0"}

        request_result = await db_session.execute(
            select(RenewalRequest).where(RenewalRequest.id == request_id)
        )
        renewal_request = request_result.scalar_one_or_none()
        if not renewal_request:
            return {"success": False, "error": "续期请求不存在"}
        if renewal_request.status != "pending":
            return {
                "success": False,
                "error": f"该续期请求当前状态为 {renewal_request.status}，无法重复处理",
            }

        # 条件 update：仅当状态仍为 pending 时占位为 extended，避免并发双扣
        claim_stmt = (
            update(RenewalRequest)
            .where(
                RenewalRequest.id == request_id,
                RenewalRequest.status == "pending",
            )
            .values(status="extended")
        )
        claim_result = await db_session.execute(claim_stmt)
        if (claim_result.rowcount or 0) == 0:
            await db_session.rollback()
            return {
                "success": False,
                "error": "该续期请求已被其他操作处理，请刷新页面后再试",
            }

        code_result = await db_session.execute(
            select(RedemptionCode).where(RedemptionCode.code == renewal_request.code)
        )
        redemption_code = code_result.scalar_one_or_none()
        if not redemption_code:
            # 占位回退成 ignored，记录"已销毁"原因
            await db_session.execute(
                update(RenewalRequest)
                .where(RenewalRequest.id == request_id)
                .values(
                    status="ignored",
                    handled_at=get_now(),
                    admin_note=admin_note or "兑换码不存在或已销毁",
                    extension_days=None,
                )
            )
            await db_session.commit()
            return {"success": False, "error": "兑换码不存在或已销毁，无法续期"}

        redemption_code.extension_days = int(getattr(redemption_code, "extension_days", 0) or 0) + extension_days
        expiry_date = await self._resolve_warranty_expiry_date(
            db_session,
            redemption_code,
            force_recompute=True,
        )
        redemption_code.warranty_expires_at = expiry_date
        if expiry_date and expiry_date >= get_now() and redemption_code.used_at:
            redemption_code.status = "used"

        # 把已经占位的 request 行补上结果字段
        await db_session.execute(
            update(RenewalRequest)
            .where(RenewalRequest.id == request_id)
            .values(
                handled_at=get_now(),
                extension_days=extension_days,
                admin_note=(admin_note or "").strip() or None,
            )
        )
        await db_session.commit()

        return {
            "success": True,
            "message": f"已成功续期 {extension_days} 天",
            "warranty_expires_at": expiry_date.isoformat() if expiry_date else None,
            "remaining_warranty_days": self._remaining_warranty_days(expiry_date),
        }

    async def ignore_renewal_request(
        self,
        db_session: AsyncSession,
        request_id: int,
        admin_note: Optional[str] = None,
    ) -> Dict[str, Any]:
        """忽略续期请求。

        与 extend 一样使用条件 UPDATE 守住 pending 状态，避免把已 extended/ignored
        的请求覆盖回去。
        """
        request_result = await db_session.execute(
            select(RenewalRequest).where(RenewalRequest.id == request_id)
        )
        renewal_request = request_result.scalar_one_or_none()
        if not renewal_request:
            return {"success": False, "error": "续期请求不存在"}
        if renewal_request.status != "pending":
            return {
                "success": False,
                "error": f"该续期请求当前状态为 {renewal_request.status}，无法重复处理",
            }

        claim_stmt = (
            update(RenewalRequest)
            .where(
                RenewalRequest.id == request_id,
                RenewalRequest.status == "pending",
            )
            .values(
                status="ignored",
                handled_at=get_now(),
                admin_note=(admin_note or "").strip() or None,
            )
        )
        claim_result = await db_session.execute(claim_stmt)
        if (claim_result.rowcount or 0) == 0:
            await db_session.rollback()
            return {
                "success": False,
                "error": "该续期请求已被其他操作处理，请刷新页面后再试",
            }

        await db_session.commit()
        return {"success": True, "message": "已忽略该续期请求"}

    async def check_warranty_status(
        self,
        db_session: AsyncSession,
        email: Optional[str] = None,
        code: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        检查用户质保状态

        Args:
            db_session: 数据库会话
            email: 用户邮箱
            code: 兑换码

        Returns:
            结果字典,包含 success, has_warranty, warranty_valid, warranty_expires_at, 
            banned_teams, can_reuse, original_code, error
        """
        try:
            if email is None or code is None:
                return {
                    "success": False,
                    "error": "必须同时提供邮箱和兑换码"
                }

            # 入口归一化 email，限流和查询都按归一化后的值。
            email = self.team_service._normalize_member_email(email)
            code = str(code).strip()
            if not email or not code:
                return {
                    "success": False,
                    "error": "必须同时提供邮箱和兑换码",
                }

            # 0. 频率限制 (每个邮箱或每个码 30 秒只能查一次)
            now = datetime.now()
            _prune_query_rate_limit(now)
            limit_key = ("email_code", email, code)
            last_time = _query_rate_limit.get(limit_key)
            if last_time and (now - last_time).total_seconds() < _QUERY_RATE_LIMIT_WINDOW_SECONDS:
                wait_time = int(_QUERY_RATE_LIMIT_WINDOW_SECONDS - (now - last_time).total_seconds())
                return {
                    "success": False,
                    "error": f"查询太频繁,请 {wait_time} 秒后再试"
                }
            _query_rate_limit[limit_key] = now
            warranty_expiration_mode = await settings_service.get_warranty_expiration_mode(db_session)
            auto_kick_enabled_raw = await settings_service.get_setting(
                db_session,
                "warranty_auto_kick_enabled",
                "false",
            )
            auto_kick_enabled = str(auto_kick_enabled_raw).lower() in {"1", "true", "yes", "on"}
            renewal_reminder_days = await self._get_renewal_reminder_days(db_session)

            # 1. 查找兑换记录和相关联的 Team, Code
            records_data = []

            if code and email:
                # 匿名查询必须同时证明“知道兑换码”和“知道原兑换邮箱”。联合过滤
                # 防止仅凭枚举邮箱或兑换码读取其他用户的完整兑换历史。
                stmt = (
                    select(RedemptionRecord, RedemptionCode, Team)
                    .options(selectinload(RedemptionRecord.redemption_code), selectinload(RedemptionRecord.team))
                    .join(RedemptionCode, RedemptionRecord.code == RedemptionCode.code)
                    .join(Team, RedemptionRecord.team_id == Team.id)
                    .where(
                        RedemptionCode.code == code,
                        func.lower(RedemptionRecord.email) == email,
                    )
                    .order_by(RedemptionRecord.redeemed_at.desc())
                )
                result = await db_session.execute(stmt)
                records_data = result.all()

                # 错误邮箱必须得到与不存在记录一致的响应，不能暴露码的状态、
                # 质保属性或真实持有人。只有完全没有历史记录的未用码才展示码本身。
                if not records_data:
                    any_record_stmt = select(RedemptionRecord.id).where(
                        RedemptionRecord.code == code
                    ).limit(1)
                    any_record = (await db_session.execute(any_record_stmt)).scalar_one_or_none()
                    if any_record is not None:
                        return {
                            "success": True,
                            "has_warranty": False,
                            "warranty_valid": False,
                            "warranty_expires_at": None,
                            "banned_teams": [],
                            "can_reuse": False,
                            "original_code": None,
                            "records": [],
                            "message": "未找到兑换记录",
                        }

                    stmt = select(RedemptionCode).where(RedemptionCode.code == code)
                    result = await db_session.execute(stmt)
                    redemption_code_obj = result.scalar_one_or_none()
                    # 无兑换记录时，只能展示明确从未使用过的码。历史迁移或异常
                    # 数据可能留下状态/归属字段而没有 RedemptionRecord；这些码不能
                    # 因查询邮箱不匹配而泄露状态、质保信息或原兑换码。
                    is_pristine_unused_code = (
                        redemption_code_obj is not None
                        and redemption_code_obj.status == "unused"
                        and redemption_code_obj.used_by_email is None
                        and redemption_code_obj.used_team_id is None
                        and redemption_code_obj.used_at is None
                    )
                    if not is_pristine_unused_code:
                        return {
                            "success": True,
                            "has_warranty": False,
                            "warranty_valid": False,
                            "warranty_expires_at": None,
                            "banned_teams": [],
                            "can_reuse": False,
                            "original_code": None,
                            "records": [],
                            "message": "未找到兑换记录",
                        }

                    expiry_date = await self._resolve_warranty_expiry_date(
                        db_session,
                        redemption_code_obj,
                        expiration_mode=warranty_expiration_mode
                    )
                    is_valid = self._is_warranty_valid(redemption_code_obj, expiry_date)

                    # 只有码没有记录的情况
                    return {
                        "success": True,
                        "has_warranty": redemption_code_obj.has_warranty,
                        "warranty_valid": is_valid,
                        "warranty_expires_at": expiry_date.isoformat() if expiry_date else None,
                        "banned_teams": [],
                        "can_reuse": False,
                        "original_code": redemption_code_obj.code,
                        "records": [{
                            "code": redemption_code_obj.code,
                            "has_warranty": redemption_code_obj.has_warranty,
                            "warranty_valid": is_valid,
                            "status": redemption_code_obj.status,
                            "used_at": None,
                            "team_id": None,
                            "team_name": None,
                            "team_status": None,
                            "team_expires_at": None,
                            "warranty_expires_at": expiry_date.isoformat() if expiry_date else None
                        }],
                        "message": "兑换码尚未被使用"
                    }

            if not records_data:
                return {
                    "success": True,
                    "has_warranty": False,
                    "warranty_valid": False,
                    "warranty_expires_at": None,
                    "banned_teams": [],
                    "can_reuse": False,
                    "original_code": None,
                    "records": [],
                    "message": "未找到兑换记录"
                }

            # 2. 处理记录并进行必要的实时同步
            final_records = []
            banned_teams_info = []
            has_any_warranty = False
            primary_warranty_valid = False
            primary_expiry = None
            primary_code = None
            can_reuse = False
            suspected_inconsistent_count = 0
            confirmed_removed_count = 0

            for record, code_obj, team in records_data:
                # 1.1 实时一致性校验 (自愈逻辑)
                # 如果数据库有记录，但 API 列表里没你，说明是虚假成功，直接后台修复
                if team.status != "banned" and team.status != "expired":
                    logger.info(f"质保查询: 正在实时测试 Team {team.id} ({team.team_name}) 的状态")
                    sync_res = await self.team_service.sync_team_info(team.id, db_session)
                    member_emails = {
                        self.team_service._normalize_member_email(item)
                        for item in sync_res.get("member_emails", [])
                    }
                    member_emails.discard("")
                    
                    if (
                        not sync_res.get("success")
                        or self.team_service._normalize_member_email(record.email) not in member_emails
                    ):
                        expiry_date = await self._resolve_warranty_expiry_date(
                            db_session,
                            code_obj,
                            reference_record=record,
                            expiration_mode=warranty_expiration_mode
                        )
                        is_valid = self._is_warranty_valid(code_obj, expiry_date)
                        if code_obj.has_warranty:
                            has_any_warranty = True
                            if primary_code is None:
                                primary_warranty_valid = is_valid
                                primary_expiry = expiry_date
                                primary_code = code_obj.code
                        removed_mapping = None
                        if sync_res.get("success"):
                            mapping_stmt = select(TeamEmailMapping).where(
                                TeamEmailMapping.team_id == team.id,
                                TeamEmailMapping.email == self.team_service._normalize_member_email(record.email),
                                TeamEmailMapping.status == "removed",
                            )
                            removed_mapping = (
                                await db_session.execute(mapping_stmt)
                            ).scalar_one_or_none()

                        if removed_mapping:
                            confirmed_removed_count += 1
                            displayed_team_status = "removed"
                            logger.info(
                                "质保查询确认成员已移除 (Email: %s, Team: %s)，保留历史记录用于售后",
                                record.email,
                                team.id,
                            )
                        else:
                            suspected_inconsistent_count += 1
                            displayed_team_status = "suspected_inconsistent"
                            logger.warning(
                                f"质保查询发现疑似孤儿记录 (Email: {record.email}, Team: {team.id})，"
                                "为避免误删售后证据，本次仅标记异常，不执行自动清理。"
                            )
                        remaining_days = self._remaining_warranty_days(expiry_date)
                        final_records.append({
                            "code": code_obj.code,
                            "has_warranty": code_obj.has_warranty,
                            "warranty_valid": is_valid,
                            "warranty_expires_at": expiry_date.isoformat() if expiry_date else None,
                            "status": code_obj.status,
                            "used_at": record.redeemed_at.isoformat() if record.redeemed_at else None,
                            "team_id": team.id,
                            "team_name": team.team_name,
                            "team_status": displayed_team_status,
                            "team_expires_at": team.expires_at.isoformat() if team.expires_at else None,
                            "email": record.email,
                            "device_code_auth_enabled": team.device_code_auth_enabled,
                            "remaining_warranty_days": remaining_days,
                            "auto_kick_enabled": auto_kick_enabled,
                            "renewal_reminder_days": renewal_reminder_days,
                            "should_show_renewal_reminder": bool(
                                code_obj.has_warranty
                                and is_valid
                                and auto_kick_enabled
                                and remaining_days is not None
                                and remaining_days <= renewal_reminder_days
                            ),
                        })
                        continue

                # 动态计算/提取质保信息
                expiry_date = await self._resolve_warranty_expiry_date(
                    db_session,
                    code_obj,
                    reference_record=record,
                    expiration_mode=warranty_expiration_mode
                )
                is_valid = self._is_warranty_valid(code_obj, expiry_date)

                if code_obj.has_warranty:
                    has_any_warranty = True
                    # 以最近的一个质保码作为主要质保状态参考
                    if primary_code is None:
                        primary_warranty_valid = is_valid
                        primary_expiry = expiry_date
                        primary_code = code_obj.code

                # 记录封号 Team
                if team.status == "banned":
                    banned_teams_info.append({
                        "team_id": team.id,
                        "team_name": team.team_name,
                        "email": team.email,
                        "banned_at": team.last_sync.isoformat() if team.last_sync else None
                    })

                remaining_days = self._remaining_warranty_days(expiry_date)
                final_records.append({
                    "code": code_obj.code,
                    "has_warranty": code_obj.has_warranty,
                    "warranty_valid": is_valid,
                    "warranty_expires_at": expiry_date.isoformat() if expiry_date else None,
                    "status": code_obj.status,
                    "used_at": record.redeemed_at.isoformat() if record.redeemed_at else None,
                    "team_id": team.id,
                    "team_name": team.team_name,
                    "team_status": team.status,
                    "team_expires_at": team.expires_at.isoformat() if team.expires_at else None,
                    "email": record.email,
                    "device_code_auth_enabled": team.device_code_auth_enabled,
                    "remaining_warranty_days": remaining_days,
                    "auto_kick_enabled": auto_kick_enabled,
                    "renewal_reminder_days": renewal_reminder_days,
                    "should_show_renewal_reminder": bool(
                        code_obj.has_warranty
                        and is_valid
                        and auto_kick_enabled
                        and remaining_days is not None
                        and remaining_days <= renewal_reminder_days
                    ),
                })

            # 3. 判断是否可以重复使用 (只要有有效的质保码且有被封的 Team)
            if (
                has_any_warranty
                and primary_warranty_valid
                and (len(banned_teams_info) > 0 or confirmed_removed_count > 0)
            ):
                # 进一步验证 (使用现有的 validate_warranty_reuse 逻辑)
                # 这里为了简单直接复用逻辑判断
                can_reuse = True

            # 4. 最终状态判定
            message = "查询成功"
            if has_any_warranty and not final_records and records_data:
                # 这种情况说明刚才所有记录都被自愈逻辑删除了（全是虚假成功）
                message = "系统发现您的兑换记录存在同步异常，已为您自动修复！您的兑换码已恢复，请返回兑换页面重新提交一次即可。"
                can_reuse = True
            elif suspected_inconsistent_count > 0:
                message = "检测到部分兑换记录与远端成员状态不一致；系统已保留原始记录，请联系管理员进一步核查。"

            return {
                "success": True,
                "has_warranty": has_any_warranty,
                "warranty_valid": primary_warranty_valid,
                "warranty_expires_at": primary_expiry.isoformat() if primary_expiry else None,
                "banned_teams": banned_teams_info,
                "can_reuse": can_reuse,
                "original_code": primary_code,
                "records": final_records,
                "message": message
            }

        except Exception as e:
            logger.error(f"检查质保状态失败: {e}")
            return {
                "success": False,
                "error": f"检查质保状态失败: {str(e)}"
            }

    async def scan_expired_warranty_codes(
        self,
        db_session: AsyncSession,
        limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        """扫描按当前质保模式已过期、且仍绑定 Team/邮箱的兑换码。

        覆盖范围：质保码 + 无质保码。
        - 质保码：按 ``warranty_days + extension_days`` 计算到期。
        - 无质保码：按全局设置 ``auto_kick_usage_period_days + extension_days`` 计算到期。
        起算时间统一沿用 ``warranty_expiration_mode`` 的选择。

        豁免规则：若 ``warranty_auto_kick_enabled_since`` 已记录且兑换码的
        ``used_at`` < 该时间戳（即开关启用之前就已经使用的兑换码），
        则永久豁免自动踢人，避免对历史用户突然生效。
        """
        try:
            expiration_mode = await settings_service.get_warranty_expiration_mode(db_session)
            usage_period_days = await self._get_auto_kick_usage_period_days(db_session)

            # 读取主开关的启用起点，用于豁免历史用户。
            enabled_since: Optional[datetime] = None
            since_raw = await settings_service.get_setting(
                db_session, "warranty_auto_kick_enabled_since", ""
            )
            if since_raw:
                try:
                    enabled_since = datetime.fromisoformat(str(since_raw).strip())
                except ValueError:
                    enabled_since = None

            # 单次聚合查询每个候选码的 first redeemed_at 和 record_count，避免 N+1。
            agg_subq = (
                select(
                    RedemptionRecord.code.label("code"),
                    func.min(RedemptionRecord.redeemed_at).label("first_redeemed_at"),
                    func.count(RedemptionRecord.id).label("record_count"),
                )
                .group_by(RedemptionRecord.code)
                .subquery()
            )

            stmt = (
                select(RedemptionCode, agg_subq.c.first_redeemed_at, agg_subq.c.record_count)
                .outerjoin(agg_subq, agg_subq.c.code == RedemptionCode.code)
                .where(
                    RedemptionCode.used_by_email.is_not(None),
                    RedemptionCode.used_team_id.is_not(None),
                    RedemptionCode.used_at.is_not(None),
                    or_(RedemptionCode.reusable_by_seat.is_(False), RedemptionCode.reusable_by_seat.is_(None)),
                )
                .order_by(RedemptionCode.used_at.asc(), RedemptionCode.id.asc())
            )
            if limit and limit > 0:
                stmt = stmt.limit(limit)

            result = await db_session.execute(stmt)
            rows = result.all()

            now = get_now()
            candidates: List[Dict[str, Any]] = []
            exempted_count = 0
            for redemption_code, first_redeemed_at, record_count in rows:
                if expiration_mode == WARRANTY_EXPIRATION_MODE_REFRESH_ON_REDEEM:
                    start_time = redemption_code.used_at
                else:
                    start_time = first_redeemed_at or redemption_code.used_at
                if not start_time:
                    continue

                # 豁免：开关启用之前就已经使用的兑换码不参与自动踢人。
                # 以兑换码首次被使用的时间（used_at）与 enabled_since 比较；
                # 没有 used_at 时 fallback 到 start_time。
                if enabled_since is not None:
                    reference_time = redemption_code.used_at or start_time
                    if reference_time < enabled_since:
                        exempted_count += 1
                        continue

                days = self._get_total_usage_days_for_code(redemption_code, usage_period_days)
                expiry_date = start_time + timedelta(days=days)
                if expiry_date >= now:
                    continue

                normalized_email = self.team_service._normalize_member_email(redemption_code.used_by_email)
                if not normalized_email:
                    continue

                candidates.append({
                    "code": redemption_code.code,
                    "email": normalized_email,
                    "team_id": redemption_code.used_team_id,
                    "used_at": redemption_code.used_at.isoformat() if redemption_code.used_at else None,
                    "warranty_expires_at": expiry_date.isoformat(),
                    "expires_at": expiry_date.isoformat(),
                    "has_warranty": bool(redemption_code.has_warranty),
                    "record_count": int(record_count or 0),
                    "expiration_mode": expiration_mode,
                    "usage_period_days": usage_period_days,
                })

            return {
                "success": True,
                "codes": candidates,
                "total": len(candidates),
                "exempted": exempted_count,
                "enabled_since": enabled_since.isoformat() if enabled_since else None,
                "error": None,
            }
        except Exception as e:
            logger.exception("扫描过期兑换码失败")
            return {
                "success": False,
                "codes": [],
                "total": 0,
                "error": f"扫描过期兑换码失败: {str(e)}",
            }

    async def kick_and_destroy_expired_warranty_code(
        self,
        db_session: AsyncSession,
        code: str,
        *,
        enforce_enabled: bool = False,
    ) -> Dict[str, Any]:
        from app.services.redeem_flow import _code_lock_manager, _team_lock_manager
        normalized_code = str(code or "").strip()
        async with _code_lock_manager.acquire(normalized_code):
            team_id = await db_session.scalar(select(RedemptionCode.used_team_id).where(
                RedemptionCode.code == normalized_code
            ))
            await db_session.rollback()
            if team_id is None:
                return await self._kick_and_destroy_expired_code_locked(db_session, normalized_code, enforce_enabled=enforce_enabled)
            async with _team_lock_manager.acquire(team_id):
                return await self._kick_and_destroy_expired_code_locked(db_session, normalized_code, enforce_enabled=enforce_enabled)

    async def _kick_and_destroy_expired_code_locked(
        self,
        db_session: AsyncSession,
        code: str,
        *,
        enforce_enabled: bool = False,
    ) -> Dict[str, Any]:
        """对单个已过期兑换码执行踢人与销毁。

        覆盖范围：质保码 + 无质保码。
        - 质保码：用 ``warranty_days + extension_days`` 判定是否过期。
        - 无质保码：用全局 ``auto_kick_usage_period_days + extension_days`` 判定。

        返回值包含 ``category`` 字段：
        - ``destroyed``：成功踢人并销毁
        - ``skipped``：因数据状态无需处理（如已销毁、尚未过期、绑定信息不完整）
        - ``failed``：远端调用或本地写入失败
        """
        try:
            normalized_code = str(code or "").strip()
            if not normalized_code:
                return {
                    "success": False,
                    "code": code,
                    "category": "skipped",
                    "skip_reason": "empty_code",
                    "error": "兑换码不能为空",
                }

            # 用 with_for_update 锁住该行：确保 admin 此时的 extend_warranty_request 排队
            # 在我们之前/之后整体写入，避免我们读到旧的 extension_days 后仍然误判踢人。
            try:
                stmt = (
                    select(RedemptionCode)
                    .where(RedemptionCode.code == normalized_code)
                    .with_for_update()
                )
                result = await db_session.execute(stmt)
            except Exception:
                # SQLite 不支持 SELECT ... FOR UPDATE，回退为普通查询；
                # 真正的并发收敛在仍由"重读 + 重新计算 expiry"的逻辑保证。
                result = await db_session.execute(
                    select(RedemptionCode).where(RedemptionCode.code == normalized_code)
                )
            redemption_code = result.scalar_one_or_none()
            if not redemption_code:
                return {
                    "success": True,
                    "code": normalized_code,
                    "category": "skipped",
                    "skip_reason": "already_destroyed",
                    "action": "already_destroyed",
                    "message": "兑换码已不存在",
                    "error": None,
                }

            # 拿到行锁后强制刷新最新值，否则 ORM 可能仍命中 session 缓存里的旧对象，
            # 拿不到 admin 在中间提交的 extension_days。
            try:
                await db_session.refresh(redemption_code)
            except Exception:
                pass

            if redemption_code.reusable_by_seat:
                return {"success": True, "code": normalized_code, "category": "skipped", "skip_reason": "shared_code"}

            expiration_mode = await settings_service.get_warranty_expiration_mode(db_session)
            usage_period_days = await self._get_auto_kick_usage_period_days(db_session)
            expiry_date = await self._resolve_auto_kick_expiry_date(
                db_session,
                redemption_code,
                expiration_mode=expiration_mode,
                usage_period_days=usage_period_days,
            )
            if not expiry_date or expiry_date >= get_now():
                return {
                    "success": True,
                    "code": normalized_code,
                    "category": "skipped",
                    "skip_reason": "not_expired",
                    "error": None,
                }

            team_id = redemption_code.used_team_id
            email = self.team_service._normalize_member_email(redemption_code.used_by_email)
            if not team_id or not email:
                return {
                    "success": True,
                    "code": normalized_code,
                    "category": "skipped",
                    "skip_reason": "missing_binding",
                    "error": None,
                }

            team_result = await db_session.execute(select(Team).where(Team.id == team_id))
            team = team_result.scalar_one_or_none()
            if not team:
                # Team 已被管理员删除：用户已不在任何 Team 中，直接销毁兑换码即可
                from app.services.redemption import redemption_service
                destroy_result = await redemption_service.destroy_code_with_records(normalized_code, db_session)
                if not destroy_result.get("success"):
                    return {
                        "success": False,
                        "code": normalized_code,
                        "team_id": team_id,
                        "email": email,
                        "category": "failed",
                        "error": destroy_result.get("error") or "销毁兑换码失败",
                    }
                return {
                    "success": True,
                    "code": normalized_code,
                    "team_id": team_id,
                    "email": email,
                    "category": "destroyed",
                    "action": "destroyed_after_team_missing",
                    "message": destroy_result.get("message") or "Team 已不存在，已直接销毁兑换码",
                    "destroyed_records": destroy_result.get("deleted_records", 0),
                    "dismissed_renewal_requests": destroy_result.get("dismissed_renewal_requests", 0),
                    "warranty_expires_at": expiry_date.isoformat(),
                }

            from app.services.redemption import redemption_service

            async def before_remove():
                fresh = (await db_session.execute(select(RedemptionCode).where(
                    RedemptionCode.code == normalized_code
                ).execution_options(populate_existing=True))).scalar_one_or_none()
                reason = None
                if fresh is None or fresh.reusable_by_seat:
                    reason = "code_changed"
                elif fresh.used_team_id != team_id or self.team_service._normalize_member_email(fresh.used_by_email) != email:
                    reason = "binding_changed"
                else:
                    mode = settings_service.normalize_warranty_expiration_mode(await self._get_fresh_setting(
                        db_session, "warranty_expiration_mode", "first_use",
                    ))
                    period = self._normalize_auto_kick_usage_period_days(await self._get_fresh_setting(
                        db_session, "auto_kick_usage_period_days", "30",
                    ))
                    current_expiry = await self._resolve_auto_kick_expiry_date(
                        db_session, fresh, expiration_mode=mode, usage_period_days=period,
                    )
                    if not current_expiry or current_expiry >= get_now():
                        reason = "not_expired"
                    if enforce_enabled:
                        enabled = await self._get_fresh_setting(db_session, "warranty_auto_kick_enabled", "false")
                        since_raw = await self._get_fresh_setting(db_session, "warranty_auto_kick_enabled_since", "")
                        try:
                            since = datetime.fromisoformat(since_raw) if since_raw else None
                        except ValueError:
                            since = None
                        if str(enabled).lower() not in {"true", "1", "yes", "on"}:
                            reason = "disabled"
                        elif since and fresh.used_at and fresh.used_at < since:
                            reason = "outside_enabled_window"
                if reason:
                    return {"success": True, "code": normalized_code, "category": "skipped", "skip_reason": reason}
                if await redemption_service.has_other_membership(
                    db_session, code=normalized_code, team_id=team_id, email=email,
                ):
                    return {"success": True, "preserve_membership": True, "message": "保留该邮箱的其他有效成员资格"}
                return None

            removal_result = await before_remove()
            if removal_result is None:
                removal_result = await self.team_service.remove_invite_or_member(
                    team_id, email, db_session, before_remove=before_remove,
                )
            if removal_result.get("category") == "skipped":
                return removal_result
            removal_message = str(removal_result.get("message") or "")
            removal_error = str(removal_result.get("error") or "")
            removal_success = bool(removal_result.get("success"))
            already_absent = "成员已不存在" in removal_message

            if not removal_success and not already_absent:
                return {
                    "success": False,
                    "code": normalized_code,
                    "team_id": team_id,
                    "email": email,
                    "category": "failed",
                    "error": removal_error or removal_message or "移除成员失败",
                }

            from app.services.redemption import redemption_service

            destroy_result = await redemption_service.destroy_code_with_records(normalized_code, db_session)
            if not destroy_result.get("success"):
                return {
                    "success": False,
                    "code": normalized_code,
                    "team_id": team_id,
                    "email": email,
                    "category": "failed",
                    "error": destroy_result.get("error") or "销毁兑换码失败",
                }

            return {
                "success": True,
                "code": normalized_code,
                "team_id": team_id,
                "email": email,
                "category": "destroyed",
                "action": "destroyed_preserving_membership" if removal_result.get("preserve_membership") else ("destroyed_after_absent" if already_absent else "kicked_and_destroyed"),
                "message": destroy_result.get("message") or "自动踢人并销毁兑换码成功",
                "destroyed_records": destroy_result.get("deleted_records", 0),
                "dismissed_renewal_requests": destroy_result.get("dismissed_renewal_requests", 0),
                "warranty_expires_at": expiry_date.isoformat(),
            }
        except Exception as e:
            logger.exception("执行自动踢人并销毁兑换码失败")
            return {
                "success": False,
                "code": code,
                "category": "failed",
                "error": f"执行自动踢人并销毁兑换码失败: {str(e)}",
            }

    async def run_warranty_auto_kick(
        self,
        db_session: AsyncSession,
        limit: Optional[int] = None,
        enforce_enabled: bool = False,
    ) -> Dict[str, Any]:
        """扫描并执行整轮兑换码过期自动踢人任务（涵盖质保码与无质保码）。

        ``enforce_enabled`` 仅供定时入口使用；手工扫描/踢人调用保持原有可用性。
        """
        async def is_enabled() -> bool:
            enabled = await settings_service.get_setting(
                db_session,
                "warranty_auto_kick_enabled",
                "false",
                use_cache=False,
            )
            return str(enabled).strip().lower() in ("1", "true", "yes", "on")

        if enforce_enabled and not await is_enabled():
            return {
                "success": True,
                "enabled": False,
                "scanned": 0,
                "expired_candidates": 0,
                "processed": 0,
                "destroyed": 0,
                "skipped": 0,
                "failed": 0,
                "dismissed_renewal_requests": 0,
                "error": None,
                "results": [],
            }

        scan_result = await self.scan_expired_warranty_codes(db_session, limit=limit)
        if not scan_result.get("success"):
            return {
                "success": False,
                "scanned": 0,
                "expired_candidates": 0,
                "processed": 0,
                "destroyed": 0,
                "skipped": 0,
                "failed": 0,
                "error": scan_result.get("error") or "扫描失败",
                "results": [],
            }

        candidates = scan_result.get("codes", [])
        results: List[Dict[str, Any]] = []
        destroyed = 0
        skipped = 0
        failed = 0
        dismissed_renewal_requests = 0
        stopped_by_disabled = False

        for candidate in candidates:
            if enforce_enabled and not await is_enabled():
                stopped_by_disabled = True
                break
            guard_kwargs = {"enforce_enabled": True} if enforce_enabled else {}
            item_result = await self.kick_and_destroy_expired_warranty_code(db_session, candidate.get("code", ""), **guard_kwargs)
            results.append(item_result)
            category = item_result.get("category")
            if category == "destroyed":
                destroyed += 1
                dismissed_renewal_requests += int(item_result.get("dismissed_renewal_requests", 0) or 0)
            elif category == "skipped":
                skipped += 1
            else:
                failed += 1

        return {
            "success": failed == 0,
            "scanned": scan_result.get("total", 0),
            "expired_candidates": len(candidates),
            "processed": destroyed,
            "destroyed": destroyed,
            "skipped": skipped,
            "failed": failed,
            "dismissed_renewal_requests": dismissed_renewal_requests,
            "enabled": not stopped_by_disabled,
            "stopped_by_disabled": stopped_by_disabled,
            "error": None if failed == 0 else "部分过期兑换码处理失败",
            "results": results,
        }

    async def scan_unauthorized_team_members(
        self,
        db_session: AsyncSession,
    ) -> Dict[str, Any]:
        """扫描所有 Team 中的"非授权成员"。

        定义为：仍处于 invited / joined 状态的 TeamEmailMapping，且全部满足：
        - 本轮入组时间不早于 ``auto_kick_unauthorized_enabled_since``：仅在
          开关启用之后新加入的成员才参与扫描，避免误杀历史已存在的成员；
        - 邮箱不是该 Team 的管理员邮箱（``team.email``）；
        - 该映射 ``is_admin_invited`` 不为 True（非后台手工邀请）；
        - 不存在 (team_id, email) 的 ``RedemptionRecord``（非通过兑换码加入）。
        """
        try:
            enabled = await self._get_fresh_setting(
                db_session, "auto_kick_unauthorized_enabled", "false"
            )
            if str(enabled).strip().lower() not in ("1", "true", "yes", "on"):
                return {
                    "success": True,
                    "candidates": [],
                    "total": 0,
                    "enabled": False,
                    "enabled_since": None,
                    "error": None,
                }

            since_raw = await self._get_fresh_setting(
                db_session, "auto_kick_unauthorized_enabled_since", ""
            )
            enabled_since: Optional[datetime] = None
            if since_raw:
                try:
                    enabled_since = datetime.fromisoformat(str(since_raw).strip())
                except ValueError:
                    enabled_since = None
            if not enabled_since:
                # 没有有效的启用时间戳时不做任何动作，避免误判存量成员。
                return {
                    "success": True,
                    "candidates": [],
                    "total": 0,
                    "enabled": True,
                    "enabled_since": None,
                    "error": None,
                }

            # 1. 按本轮成员生命周期起点筛选。旧数据没有
            #    membership_started_at 时才回退 created_at。
            lifecycle_started_at = func.coalesce(
                TeamEmailMapping.membership_started_at,
                TeamEmailMapping.created_at,
            )
            stmt = (
                select(TeamEmailMapping, Team)
                .join(Team, Team.id == TeamEmailMapping.team_id)
                .where(
                    TeamEmailMapping.status.in_(("invited", "joined")),
                    TeamEmailMapping.is_admin_invited.is_(False),
                    lifecycle_started_at.is_not(None),
                    lifecycle_started_at >= enabled_since,
                )
                .order_by(TeamEmailMapping.team_id.asc(), TeamEmailMapping.id.asc())
            )
            result = await db_session.execute(stmt)
            rows = result.all()

            if not rows:
                return {
                    "success": True,
                    "candidates": [],
                    "total": 0,
                    "enabled": True,
                    "enabled_since": enabled_since.isoformat(),
                    "error": None,
                }

            # 2. 过滤：Team 管理员邮箱 / 有 RedemptionRecord 的成员
            pairs = [
                (m.team_id, self.team_service._normalize_member_email(m.email))
                for m, _ in rows
            ]
            unique_emails = sorted({email for _, email in pairs if email})

            redeem_pairs: set = set()
            if unique_emails:
                rec_stmt = select(RedemptionRecord.team_id, RedemptionRecord.email).where(
                    func.lower(func.trim(RedemptionRecord.email)).in_(unique_emails)
                )
                rec_result = await db_session.execute(rec_stmt)
                redeem_pairs = {
                    (int(team_id), self.team_service._normalize_member_email(email))
                    for team_id, email in rec_result.all()
                    if team_id and email
                }

            candidates: List[Dict[str, Any]] = []
            for mapping, team in rows:
                normalized = self.team_service._normalize_member_email(mapping.email)
                if not normalized:
                    continue
                owner_email = self.team_service._normalize_member_email(team.email)
                if owner_email and normalized == owner_email:
                    continue
                if (mapping.team_id, normalized) in redeem_pairs:
                    continue
                candidates.append({
                    "mapping_id": mapping.id,
                    "team_id": mapping.team_id,
                    "email": normalized,
                    "status": mapping.status,
                    "source": mapping.source,
                    "created_at": mapping.created_at.isoformat() if mapping.created_at else None,
                })

            return {
                "success": True,
                "candidates": candidates,
                "total": len(candidates),
                "enabled": True,
                "enabled_since": enabled_since.isoformat(),
                "error": None,
            }
        except Exception as e:
            logger.exception("扫描非授权成员失败")
            return {
                "success": False,
                "candidates": [],
                "total": 0,
                "enabled": None,
                "enabled_since": None,
                "error": f"扫描非授权成员失败: {str(e)}",
            }

    @staticmethod
    def _cleanup_skip_result(
        team_id: int,
        email: str,
        skip_reason: str,
    ) -> Dict[str, Any]:
        """构造清退资格复核的统一跳过结果。"""
        return {
            "success": True,
            "team_id": team_id,
            "email": email,
            "category": "skipped",
            "skip_reason": skip_reason,
            "error": None,
        }

    async def _check_unauthorized_cleanup_eligibility(
        self,
        db_session: AsyncSession,
        team_id: int,
        normalized_email: str,
        *,
        enforce_enabled: bool,
    ) -> Optional[Dict[str, Any]]:
        """按当前数据库状态复核非授权成员是否仍可清退。"""
        enabled_since: Optional[datetime] = None
        if enforce_enabled:
            enabled = await self._get_fresh_setting(
                db_session,
                "auto_kick_unauthorized_enabled",
                "false",
            )
            if str(enabled).strip().lower() not in ("1", "true", "yes", "on"):
                return self._cleanup_skip_result(
                    team_id, normalized_email, "automation_disabled"
                )
            since_raw = await self._get_fresh_setting(
                db_session,
                "auto_kick_unauthorized_enabled_since",
                "",
            )
            try:
                enabled_since = datetime.fromisoformat(str(since_raw).strip()) if since_raw else None
            except ValueError:
                enabled_since = None
            if not enabled_since:
                return self._cleanup_skip_result(
                    team_id, normalized_email, "missing_enabled_since"
                )

        # populate_existing 避免同一 Session identity map 返回扫描或上一次复核的旧状态。
        mapping = (await db_session.execute(
            select(TeamEmailMapping)
            .where(
                TeamEmailMapping.team_id == team_id,
                func.lower(func.trim(TeamEmailMapping.email)) == normalized_email,
            )
            .execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if not mapping or mapping.status not in ("invited", "joined"):
            return self._cleanup_skip_result(team_id, normalized_email, "no_active_mapping")
        if mapping.is_admin_invited:
            return self._cleanup_skip_result(team_id, normalized_email, "is_admin_invited")

        lifecycle_started_at = mapping.membership_started_at or mapping.created_at
        if enforce_enabled and (
            lifecycle_started_at is None or lifecycle_started_at < enabled_since
        ):
            return self._cleanup_skip_result(
                team_id, normalized_email, "outside_enabled_window"
            )

        team = (await db_session.execute(
            select(Team)
            .where(Team.id == team_id)
            .execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if team:
            owner_email = self.team_service._normalize_member_email(team.email)
            if owner_email and owner_email == normalized_email:
                return self._cleanup_skip_result(team_id, normalized_email, "team_owner")

        rec_count = (await db_session.execute(
            select(func.count(RedemptionRecord.id)).where(
                RedemptionRecord.team_id == team_id,
                func.lower(func.trim(RedemptionRecord.email)) == normalized_email,
            )
        )).scalar() or 0
        if rec_count > 0:
            return self._cleanup_skip_result(
                team_id, normalized_email, "has_redemption_record"
            )
        return None

    async def kick_unauthorized_team_member(
        self,
        db_session: AsyncSession,
        team_id: int,
        email: str,
        *,
        enforce_enabled: bool = False,
    ) -> Dict[str, Any]:
        """对单个非授权成员执行踢人。

        与 ``kick_and_destroy_expired_warranty_code`` 不同：这里**不**销毁任何
        兑换码或兑换记录（这些成员本来就没有），仅清理 Team 端成员关系并把
        TeamEmailMapping 标记为 removed (source="auto_kick_unauthorized")。
        """
        try:
            normalized_email = self.team_service._normalize_member_email(email)
            if not team_id or not normalized_email:
                return {
                    "success": False,
                    "team_id": team_id,
                    "email": email,
                    "category": "skipped",
                    "skip_reason": "invalid_target",
                    "error": "team_id 或 email 不合法",
                }

            eligibility_result = await self._check_unauthorized_cleanup_eligibility(
                db_session,
                team_id,
                normalized_email,
                enforce_enabled=enforce_enabled,
            )
            if eligibility_result is not None:
                return eligibility_result

            async def before_remove() -> Optional[Dict[str, Any]]:
                return await self._check_unauthorized_cleanup_eligibility(
                    db_session,
                    team_id,
                    normalized_email,
                    enforce_enabled=enforce_enabled,
                )

            remove_result = await self.team_service.remove_invite_or_member(
                team_id,
                normalized_email,
                db_session,
                before_remove=before_remove,
            )
            if remove_result.get("category") == "skipped":
                return remove_result
            if not remove_result.get("success"):
                return {
                    "success": False,
                    "team_id": team_id,
                    "email": normalized_email,
                    "category": "failed",
                    "error": remove_result.get("error") or "踢出非授权成员失败",
                }

            await self.team_service.mark_team_email_mapping_removed(
                team_id=team_id,
                email=normalized_email,
                db_session=db_session,
                source="auto_kick_unauthorized",
            )
            await db_session.commit()

            return {
                "success": True,
                "team_id": team_id,
                "email": normalized_email,
                "category": "kicked",
                "action": "kicked_unauthorized",
                "message": remove_result.get("message") or "已清退非授权成员",
                "error": None,
            }
        except Exception as e:
            logger.exception("清退非授权成员失败")
            return {
                "success": False,
                "team_id": team_id,
                "email": email,
                "category": "failed",
                "error": f"清退非授权成员失败: {str(e)}",
            }

    async def run_unauthorized_member_auto_kick(
        self,
        db_session: AsyncSession,
    ) -> Dict[str, Any]:
        """扫描并清退所有 Team 的非授权成员（由总开关控制）。"""
        scan_result = await self.scan_unauthorized_team_members(db_session)
        if not scan_result.get("success"):
            return {
                "success": False,
                "enabled": scan_result.get("enabled"),
                "scanned": 0,
                "kicked": 0,
                "skipped": 0,
                "failed": 0,
                "results": [],
                "error": scan_result.get("error") or "扫描失败",
            }
        if not scan_result.get("enabled"):
            return {
                "success": True,
                "enabled": False,
                "scanned": 0,
                "kicked": 0,
                "skipped": 0,
                "failed": 0,
                "results": [],
                "error": None,
            }

        candidates = scan_result.get("candidates", [])
        results: List[Dict[str, Any]] = []
        kicked = 0
        skipped = 0
        failed = 0

        for candidate in candidates:
            item_result = await self.kick_unauthorized_team_member(
                db_session,
                candidate.get("team_id"),
                candidate.get("email", ""),
                enforce_enabled=True,
            )
            results.append(item_result)
            category = item_result.get("category")
            if category == "kicked":
                kicked += 1
            elif category == "skipped":
                skipped += 1
            else:
                failed += 1

        return {
            "success": failed == 0,
            "enabled": True,
            "enabled_since": scan_result.get("enabled_since"),
            "scanned": len(candidates),
            "kicked": kicked,
            "skipped": skipped,
            "failed": failed,
            "results": results,
            "error": None if failed == 0 else "部分非授权成员处理失败",
        }

    @staticmethod
    def _normalize_admin_invited_period_days(value: Any) -> int:
        """规范化后台邀请过期踢人的期限（天）。"""
        try:
            days = int(value)
        except (TypeError, ValueError):
            days = 30
        return max(1, min(days, 3650))

    async def scan_admin_invited_expired_members(
        self,
        db_session: AsyncSession,
    ) -> Dict[str, Any]:
        """扫描所有 Team 中"后台邀请且已过期"的成员。

        定义为：仍处于 invited / joined 状态、``is_admin_invited`` 为 True 的
        TeamEmailMapping，且全部满足：
        - 本轮邀请时间不早于 ``auto_kick_admin_invited_enabled_since``：仅扫
          开关启用之后新发出的邀请，开关启用前已存在的成员永远豁免；
        - 本轮邀请时间加 ``auto_kick_admin_invited_period_days`` 后已到期。
        """
        try:
            enabled = await self._get_fresh_setting(
                db_session, "auto_kick_admin_invited_enabled", "false"
            )
            if str(enabled).strip().lower() not in ("1", "true", "yes", "on"):
                return {
                    "success": True,
                    "candidates": [],
                    "total": 0,
                    "enabled": False,
                    "enabled_since": None,
                    "period_days": None,
                    "error": None,
                }

            since_raw = await self._get_fresh_setting(
                db_session, "auto_kick_admin_invited_enabled_since", ""
            )
            enabled_since: Optional[datetime] = None
            if since_raw:
                try:
                    enabled_since = datetime.fromisoformat(str(since_raw).strip())
                except ValueError:
                    enabled_since = None
            if not enabled_since:
                # 没有有效的启用时间戳时不做任何动作，避免误判存量成员。
                return {
                    "success": True,
                    "candidates": [],
                    "total": 0,
                    "enabled": True,
                    "enabled_since": None,
                    "period_days": None,
                    "error": None,
                }

            period_raw = await self._get_fresh_setting(
                db_session, "auto_kick_admin_invited_period_days", "30"
            )
            period_days = self._normalize_admin_invited_period_days(period_raw)
            now = get_now()
            cutoff = now - timedelta(days=period_days)

            # 1. 以本轮邀请/入队的生命周期起点计时；旧数据才回退
            #    created_at，避免 removed 后重邀仍按首次创建日期被误踢。
            lifecycle_started_at = func.coalesce(
                TeamEmailMapping.membership_started_at,
                TeamEmailMapping.created_at,
            )
            stmt = (
                select(TeamEmailMapping, Team)
                .join(Team, Team.id == TeamEmailMapping.team_id)
                .where(
                    TeamEmailMapping.status.in_(("invited", "joined")),
                    TeamEmailMapping.is_admin_invited.is_(True),
                    lifecycle_started_at.is_not(None),
                    lifecycle_started_at >= enabled_since,
                    lifecycle_started_at <= cutoff,
                )
                .order_by(TeamEmailMapping.team_id.asc(), TeamEmailMapping.id.asc())
            )
            result = await db_session.execute(stmt)
            rows = result.all()

            if not rows:
                return {
                    "success": True,
                    "candidates": [],
                    "total": 0,
                    "enabled": True,
                    "enabled_since": enabled_since.isoformat(),
                    "period_days": period_days,
                    "error": None,
                }

            normalized_emails = sorted({
                self.team_service._normalize_member_email(mapping.email)
                for mapping, _ in rows
                if self.team_service._normalize_member_email(mapping.email)
            })
            redeem_pairs: set = set()
            if normalized_emails:
                rec_result = await db_session.execute(
                    select(RedemptionRecord.team_id, RedemptionRecord.email).where(
                        func.lower(func.trim(RedemptionRecord.email)).in_(normalized_emails)
                    )
                )
                redeem_pairs = {
                    (int(team_id), self.team_service._normalize_member_email(record_email))
                    for team_id, record_email in rec_result.all()
                    if team_id and record_email
                }

            candidates: List[Dict[str, Any]] = []
            for mapping, team in rows:
                normalized = self.team_service._normalize_member_email(mapping.email)
                if not normalized:
                    continue
                # owner 邮箱兜底：理论上不会被打 admin_invited，但防御性跳过。
                owner_email = self.team_service._normalize_member_email(team.email)
                if owner_email and normalized == owner_email:
                    continue
                # 后来通过兑换码获得合法资格的用户不再属于管理员邀请清退。
                if (mapping.team_id, normalized) in redeem_pairs:
                    continue
                started_at = mapping.membership_started_at or mapping.created_at
                expiry_at = started_at + timedelta(days=period_days)
                candidates.append({
                    "mapping_id": mapping.id,
                    "team_id": mapping.team_id,
                    "email": normalized,
                    "status": mapping.status,
                    "source": mapping.source,
                    "created_at": mapping.created_at.isoformat() if mapping.created_at else None,
                    "membership_started_at": started_at.isoformat() if started_at else None,
                    "expiry_at": expiry_at.isoformat(),
                })

            return {
                "success": True,
                "candidates": candidates,
                "total": len(candidates),
                "enabled": True,
                "enabled_since": enabled_since.isoformat(),
                "period_days": period_days,
                "error": None,
            }
        except Exception as e:
            logger.exception("扫描后台邀请过期成员失败")
            return {
                "success": False,
                "candidates": [],
                "total": 0,
                "enabled": None,
                "enabled_since": None,
                "period_days": None,
                "error": f"扫描失败: {str(e)}",
            }

    async def _check_admin_invited_cleanup_eligibility(
        self,
        db_session: AsyncSession,
        team_id: int,
        normalized_email: str,
        *,
        enforce_enabled: bool,
    ) -> Optional[Dict[str, Any]]:
        """按当前数据库状态复核后台邀请成员是否仍满足清退条件。"""
        enabled = await self._get_fresh_setting(
            db_session,
            "auto_kick_admin_invited_enabled",
            "false",
        )
        if enforce_enabled and str(enabled).strip().lower() not in ("1", "true", "yes", "on"):
            return self._cleanup_skip_result(
                team_id, normalized_email, "automation_disabled"
            )

        since_raw = await self._get_fresh_setting(
            db_session,
            "auto_kick_admin_invited_enabled_since",
            "",
        )
        try:
            enabled_since = datetime.fromisoformat(str(since_raw).strip()) if since_raw else None
        except ValueError:
            enabled_since = None
        period_raw = await self._get_fresh_setting(
            db_session,
            "auto_kick_admin_invited_period_days",
            "30",
        )
        period_days = self._normalize_admin_invited_period_days(period_raw)

        mapping = (await db_session.execute(
            select(TeamEmailMapping)
            .where(
                TeamEmailMapping.team_id == team_id,
                func.lower(func.trim(TeamEmailMapping.email)) == normalized_email,
            )
            .execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if not mapping or mapping.status not in ("invited", "joined"):
            return self._cleanup_skip_result(team_id, normalized_email, "no_active_mapping")
        if not mapping.is_admin_invited:
            return self._cleanup_skip_result(team_id, normalized_email, "not_admin_invited")
        if mapping.source == "admin_pending":
            return self._cleanup_skip_result(team_id, normalized_email, "invite_pending")

        lifecycle_started_at = mapping.membership_started_at or mapping.created_at
        if not lifecycle_started_at:
            return self._cleanup_skip_result(
                team_id, normalized_email, "missing_membership_started_at"
            )
        if enforce_enabled and (not enabled_since or lifecycle_started_at < enabled_since):
            return self._cleanup_skip_result(
                team_id, normalized_email, "outside_enabled_window"
            )
        if get_now() < lifecycle_started_at + timedelta(days=period_days):
            return self._cleanup_skip_result(team_id, normalized_email, "not_expired")

        rec_count = (await db_session.execute(
            select(func.count(RedemptionRecord.id)).where(
                RedemptionRecord.team_id == team_id,
                func.lower(func.trim(RedemptionRecord.email)) == normalized_email,
            )
        )).scalar() or 0
        if rec_count > 0:
            return self._cleanup_skip_result(
                team_id, normalized_email, "has_redemption_record"
            )

        team = (await db_session.execute(
            select(Team)
            .where(Team.id == team_id)
            .execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if team:
            owner_email = self.team_service._normalize_member_email(team.email)
            if owner_email and owner_email == normalized_email:
                return self._cleanup_skip_result(team_id, normalized_email, "team_owner")
        return None

    async def kick_admin_invited_expired_member(
        self,
        db_session: AsyncSession,
        team_id: int,
        email: str,
        *,
        enforce_enabled: bool = False,
    ) -> Dict[str, Any]:
        """对单个后台邀请过期成员执行踢人。

        仅清理 Team 端成员关系并把 TeamEmailMapping 标记为 removed
        (source="auto_kick_admin_invited")。`is_admin_invited` 标记保留，
        方便后续审计 / 重新邀请时识别为同一人。
        """
        try:
            normalized_email = self.team_service._normalize_member_email(email)
            if not team_id or not normalized_email:
                return {
                    "success": False,
                    "team_id": team_id,
                    "email": email,
                    "category": "skipped",
                    "skip_reason": "invalid_target",
                    "error": "team_id 或 email 不合法",
                }

            eligibility_result = await self._check_admin_invited_cleanup_eligibility(
                db_session,
                team_id,
                normalized_email,
                enforce_enabled=enforce_enabled,
            )
            if eligibility_result is not None:
                return eligibility_result

            async def before_remove() -> Optional[Dict[str, Any]]:
                return await self._check_admin_invited_cleanup_eligibility(
                    db_session,
                    team_id,
                    normalized_email,
                    enforce_enabled=enforce_enabled,
                )

            remove_result = await self.team_service.remove_invite_or_member(
                team_id,
                normalized_email,
                db_session,
                before_remove=before_remove,
            )
            if remove_result.get("category") == "skipped":
                return remove_result
            if not remove_result.get("success"):
                return {
                    "success": False,
                    "team_id": team_id,
                    "email": normalized_email,
                    "category": "failed",
                    "error": remove_result.get("error") or "踢出后台邀请过期成员失败",
                }

            await self.team_service.mark_team_email_mapping_removed(
                team_id=team_id,
                email=normalized_email,
                db_session=db_session,
                source="auto_kick_admin_invited",
            )
            await db_session.commit()

            return {
                "success": True,
                "team_id": team_id,
                "email": normalized_email,
                "category": "kicked",
                "action": "kicked_admin_invited",
                "message": remove_result.get("message") or "已踢出后台邀请过期成员",
                "error": None,
            }
        except Exception as e:
            logger.exception("踢出后台邀请过期成员失败")
            return {
                "success": False,
                "team_id": team_id,
                "email": email,
                "category": "failed",
                "error": f"踢出后台邀请过期成员失败: {str(e)}",
            }

    async def run_admin_invited_member_auto_kick(
        self,
        db_session: AsyncSession,
    ) -> Dict[str, Any]:
        """扫描并踢出所有 Team 的后台邀请过期成员（由总开关控制）。"""
        scan_result = await self.scan_admin_invited_expired_members(db_session)
        if not scan_result.get("success"):
            return {
                "success": False,
                "enabled": scan_result.get("enabled"),
                "scanned": 0,
                "kicked": 0,
                "skipped": 0,
                "failed": 0,
                "results": [],
                "error": scan_result.get("error") or "扫描失败",
            }
        if not scan_result.get("enabled"):
            return {
                "success": True,
                "enabled": False,
                "scanned": 0,
                "kicked": 0,
                "skipped": 0,
                "failed": 0,
                "results": [],
                "error": None,
            }

        candidates = scan_result.get("candidates", [])
        results: List[Dict[str, Any]] = []
        kicked = 0
        skipped = 0
        failed = 0

        for candidate in candidates:
            item_result = await self.kick_admin_invited_expired_member(
                db_session,
                candidate.get("team_id"),
                candidate.get("email", ""),
                enforce_enabled=True,
            )
            results.append(item_result)
            category = item_result.get("category")
            if category == "kicked":
                kicked += 1
            elif category == "skipped":
                skipped += 1
            else:
                failed += 1

        return {
            "success": failed == 0,
            "enabled": True,
            "enabled_since": scan_result.get("enabled_since"),
            "period_days": scan_result.get("period_days"),
            "scanned": len(candidates),
            "kicked": kicked,
            "skipped": skipped,
            "failed": failed,
            "results": results,
            "error": None if failed == 0 else "部分后台邀请过期成员处理失败",
        }

    async def validate_warranty_reuse(
        self,
        db_session: AsyncSession,
        code: str,
        email: str
    ) -> Dict[str, Any]:
        """
        验证质保码是否可重复使用

        Args:
            db_session: 数据库会话
            code: 兑换码
            email: 用户邮箱

        Returns:
            结果字典,包含 success, can_reuse, reason, error
        """
        try:
            # 入口处归一化邮箱，与 redeem_and_join_team / TeamEmailMapping
            # 的存储语义保持一致；同时所有针对 record.email 的对比都按 .lower()
            # 容忍历史数据里残留的大小写/空白差异。
            normalized_email = self.team_service._normalize_member_email(email)
            if not normalized_email:
                return {
                    "success": True,
                    "can_reuse": False,
                    "reason": "邮箱不能为空",
                    "error": None
                }
            email = normalized_email

            # 1. 查询兑换码
            stmt = select(RedemptionCode).where(RedemptionCode.code == code)
            result = await db_session.execute(stmt)
            redemption_code = result.scalar_one_or_none()

            if not redemption_code:
                return {
                    "success": True,
                    "can_reuse": False,
                    "reason": "兑换码不存在",
                    "error": None
                }

            # 2. 检查是否为质保码
            if not redemption_code.has_warranty:
                return {
                    "success": True,
                    "can_reuse": False,
                    "reason": "该兑换码不是质保兑换码",
                    "error": None
                }

            # 3. 检查质保期是否有效
            expiry_date = await self._resolve_warranty_expiry_date(db_session, redemption_code)
            if expiry_date and expiry_date < get_now():
                return {
                    "success": True,
                    "can_reuse": False,
                    "reason": "质保已过期",
                    "error": None
                }

            def _record_email_matches(record: RedemptionRecord) -> bool:
                return self.team_service._normalize_member_email(record.email) == email

            # 4. 检查该兑换码当前是否已有正在使用的活跃 Team (全局检查，不限邮箱)
            # 逻辑：如果该码名下有任何一个 Team 还是 active/full 状态且未过期，则不允许新的激活
            stmt = select(RedemptionRecord).where(RedemptionRecord.code == code)
            result = await db_session.execute(stmt)
            all_records_for_code = result.scalars().all()
            had_matching_history = any(_record_email_matches(r) for r in all_records_for_code)
            confirmed_removed_for_email = False
            confirmed_removed_records: set[tuple[int, str]] = set()
            
            for record in all_records_for_code:
                stmt = select(Team).where(Team.id == record.team_id)
                result = await db_session.execute(stmt)
                team = result.scalar_one_or_none()
                
                if team:
                    is_expired = team.expires_at and team.expires_at < get_now()
                    if team.status in ["active", "full"] and not is_expired:
                        # --- 自愈逻辑：验证是否真的在 Team 中 ---
                        # 单次远端缺失不能证明成员已被移除；sync_team_info 本身也可能
                        # 失败。历史兑换记录是售后归属证据，绝不能在这里删除。
                        logger.info(f"验证质保重复使用: 发现活跃 record，正在同步 Team {team.id} 以校验成员是否存在")
                        sync_res = await self.team_service.sync_team_info(team.id, db_session)
                        if not sync_res.get("success"):
                            return {
                                "success": True,
                                "can_reuse": False,
                                "reason": "暂时无法核验原 Team 成员状态，请稍后重试或联系管理员",
                                "error": None,
                            }

                        member_emails = {
                            self.team_service._normalize_member_email(item)
                            for item in sync_res.get("member_emails", [])
                        }
                        member_emails.discard("")

                        if self.team_service._normalize_member_email(record.email) not in member_emails:
                            mapping_stmt = select(TeamEmailMapping).where(
                                TeamEmailMapping.team_id == team.id,
                                TeamEmailMapping.email == self.team_service._normalize_member_email(record.email),
                                TeamEmailMapping.status == "removed",
                            )
                            mapping = (await db_session.execute(mapping_stmt)).scalar_one_or_none()
                            if not mapping:
                                logger.warning(
                                    "质保重复使用核验保守拒绝: Email %s 在 Team %s 的单次同步中缺失，"
                                    "但尚无可靠 removed 映射",
                                    record.email,
                                    team.id,
                                )
                                return {
                                    "success": True,
                                    "can_reuse": False,
                                    "reason": "尚无法确认您已离开原 Team，请稍后重试或联系管理员",
                                    "error": None,
                                }

                            if _record_email_matches(record):
                                confirmed_removed_for_email = True
                            confirmed_removed_records.add((
                                record.team_id,
                                self.team_service._normalize_member_email(record.email),
                            ))
                            continue

                        # 如果是同一个邮箱且确实在 Team 中，提示已在有效 Team 中
                        if _record_email_matches(record):
                            return {
                                "success": True,
                                "can_reuse": False,
                                "reason": f"您已在有效 Team 中 ({team.team_name or team.id})，不可重复兑换",
                                "error": None
                            }
                        else:
                            # 如果是不同邮箱，提示已被占用
                            return {
                                "success": True,
                                "can_reuse": False,
                                "reason": "该兑换码当前已被其他账号绑定且正在使用中。如需更换，请确保原账号已下车或原 Team 已失效。",
                                "error": None
                            }

            # 5. 查找当前用户使用该兑换码的历史记录。记录始终保留，作为邮箱
            # 归属和真实被踢后售后的依据。
            records = [r for r in all_records_for_code if _record_email_matches(r)]
            
            if not records:
                return {
                    "success": True,
                    "can_reuse": False,
                    "reason": "质保兑换码仅限原使用邮箱申请售后，不支持更名接手",
                    "error": None
                }

            # 6. 检查用户当前是否已在有效的 Team 中
            # 逻辑：如果最近一次加入的 Team 仍然有效（active/full 且未过期），则不允许重复使用
            for record in records:
                if (
                    record.team_id,
                    self.team_service._normalize_member_email(record.email),
                ) in confirmed_removed_records:
                    continue
                stmt = select(Team).where(Team.id == record.team_id)
                result = await db_session.execute(stmt)
                team = result.scalar_one_or_none()
                
                if team:
                    # 如果有任何一个关联 Team 还是 active/full 状态，且未过期
                    is_expired = team.expires_at and team.expires_at < get_now()
                    if team.status in ["active", "full"] and not is_expired:
                        return {
                            "success": True,
                            "can_reuse": False,
                            "reason": f"您已在有效 Team 中 ({team.team_name or team.id})，不可重复兑换",
                            "error": None
                        }

            # 7. 可靠的 removed 映射由显式移除或连续同步阈值产生，可证明原邮箱
            # 已下车；允许售后重兑，但不删除历史兑换记录。
            if confirmed_removed_for_email and had_matching_history:
                return {
                    "success": True,
                    "can_reuse": True,
                    "reason": "已确认您离开原 Team，可使用质保重复兑换",
                    "error": None,
                }

            # 8. 检查是否有过被封的记录
            has_banned_team = False
            for record in records:
                stmt = select(Team).where(Team.id == record.team_id)
                result = await db_session.execute(stmt)
                team = result.scalar_one_or_none()
                if team and team.status == "banned":
                    has_banned_team = True
                    break
            if has_banned_team:
                return {
                    "success": True,
                    "can_reuse": True,
                    "reason": "之前加入的 Team 已封号，可使用质保重复兑换",
                    "error": None
                }
            else:
                return {
                    "success": True,
                    "can_reuse": False,
                    "reason": "未找到被封号记录，且质保不支持正常过期或异常提示的重复兑换",
                    "error": None
                }

        except Exception as e:
            logger.error(f"验证质保码重复使用失败: {e}")
            return {
                "success": False,
                "can_reuse": False,
                "reason": None,
                "error": f"验证失败: {str(e)}"
            }


# 创建全局质保服务实例
warranty_service = WarrantyService()
