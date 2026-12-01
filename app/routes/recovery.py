"""管理员处理未知兑换邀请的恢复接口。

这些接口刻意只读远端邀请状态，绝不再次发送邀请。释放预留席位需要管理员
明确确认远端不存在该邮箱，并在同一事务内删除占位，避免重复释放。
"""
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies.auth import require_admin
from app.models import RedemptionAttempt, Setting, Team
from app.services.redeem_flow import (
    _code_lock_manager,
    _team_lock_manager,
    redeem_flow_service,
)


router = APIRouter(prefix="/admin/redemption-attempts", tags=["admin-recovery"])


class ReleaseAttemptRequest(BaseModel):
    """人工释放前必须明确确认远端不存在该邀请。"""

    confirm_no_remote_invite: Literal[True]


def _attempt_payload(attempt: RedemptionAttempt) -> dict:
    return {
        "id": attempt.id,
        "code": attempt.code,
        "email": attempt.email,
        "team_id": attempt.team_id,
        "pool_type": attempt.pool_type,
        "status": attempt.status,
        "created_at": attempt.created_at.isoformat() if attempt.created_at else None,
    }


async def _locked_attempt(db: AsyncSession, attempt_id: str) -> RedemptionAttempt | None:
    """在当前事务重新读取占位，避免按过期快照处理。"""
    result = await db.execute(
        select(RedemptionAttempt)
        .where(RedemptionAttempt.id == attempt_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


def _remote_contains_email(items: list[dict] | None, email: str, *, invite: bool = False) -> bool:
    """成员及任何状态的邀请都算远端存在，不能据此释放席位。"""
    target = redeem_flow_service.team_service._normalize_member_email(email)
    for item in items or []:
        candidate = item.get("email_address") if invite else item.get("email")
        candidate = candidate or item.get("email")
        if redeem_flow_service.team_service._normalize_member_email(candidate) == target:
            return True
    return False


@router.get("")
async def list_pending_redemption_attempts(
    db: AsyncSession = Depends(get_db),
    _current_user: dict = Depends(require_admin),
):
    """列出仍需人工核对的邀请占位。"""
    result = await db.execute(
        select(RedemptionAttempt)
        .order_by(RedemptionAttempt.created_at.asc(), RedemptionAttempt.id.asc())
    )
    attempts = result.scalars().all()
    return {
        "success": True,
        "attempts": [_attempt_payload(attempt) for attempt in attempts],
        "message": "仅列出仍保留席位、等待远端核对的兑换邀请。",
    }


@router.post("/{attempt_id}/reconcile")
async def reconcile_redemption_attempt(
    attempt_id: str,
    db: AsyncSession = Depends(get_db),
    _current_user: dict = Depends(require_admin),
):
    """只读取远端成员/邀请，发现目标邮箱时落库确认；不会发送新邀请。"""
    initial = await db.get(RedemptionAttempt, attempt_id)
    if initial is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到该待核对邀请")

    async with _code_lock_manager.acquire(initial.code):
        await db.rollback()
        attempt = await _locked_attempt(db, attempt_id)
        if attempt is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="该待核对邀请已被处理")

        recovery_key = redeem_flow_service._confirmed_invite_recovery_key(attempt.email, attempt.code)
        recovery_marker = await db.scalar(select(Setting.value).where(Setting.key == recovery_key))
        if attempt.status == "confirmed" or recovery_marker is not None:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="此前邀请已确认或已有恢复标记，需人工核对本地记录，不能重复计次。",
            )
        if attempt.status not in {"sending", "unknown"}:
            await db.rollback()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该邀请当前状态不可自动对账，请人工核对。")

        result = await redeem_flow_service._reconcile_pending_invite(db, attempt, attempt.email)
        if result.get("success"):
            result["message"] = "已核对远端邀请并完成本地确认；未发送任何新邀请。"
        return result


@router.post("/{attempt_id}/release")
async def release_redemption_attempt(
    attempt_id: str,
    request: ReleaseAttemptRequest,
    db: AsyncSession = Depends(get_db),
    _current_user: dict = Depends(require_admin),
):
    """远端成员和邀请均确认不存在目标邮箱后，原子释放一次预留席位。"""
    # 访问字段使 Pydantic 的 Literal[True] 约束在接口语义上也显式可见。
    assert request.confirm_no_remote_invite is True
    initial = await db.get(RedemptionAttempt, attempt_id)
    if initial is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到该待核对邀请")

    async with _code_lock_manager.acquire(initial.code):
        await db.rollback()
        attempt = await _locked_attempt(db, attempt_id)
        if attempt is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="该待核对邀请已被处理")
        if attempt.status == "confirmed":
            await db.rollback()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该邀请已确认，不能释放席位或重复计次。")
        if attempt.status not in {"sending", "unknown"}:
            await db.rollback()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="仅 sending 或 unknown 状态可人工释放。")

        async with _team_lock_manager.acquire(attempt.team_id):
            # 在 Team 锁内再次读取，防止等待锁期间已有其他管理员完成处理。
            await db.rollback()
            attempt = await _locked_attempt(db, attempt_id)
            if attempt is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="该待核对邀请已被处理")
            if attempt.status == "confirmed":
                await db.rollback()
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该邀请已确认，不能释放席位或重复计次。")
            if attempt.status not in {"sending", "unknown"}:
                await db.rollback()
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="仅 sending 或 unknown 状态可人工释放。")

            marker_key = redeem_flow_service._confirmed_invite_recovery_key(attempt.email, attempt.code)
            if await db.scalar(select(Setting.id).where(Setting.key == marker_key)) is not None:
                await db.rollback()
                raise HTTPException(status_code=409, detail="已有确认邀请的补偿记录，不能释放席位，请人工核对。")

            team_result = await db.execute(select(Team).where(Team.id == attempt.team_id).with_for_update())
            team = team_result.scalar_one_or_none()
            if team is None or team.pool_type != attempt.pool_type:
                await db.rollback()
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="目标 Team 不存在或兑换池不匹配，不能人工释放席位。")

            token = await redeem_flow_service.team_service.ensure_access_token(team, db)
            if not token:
                await db.rollback()
                raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="无法取得 Team 访问令牌，未释放席位。")

            try:
                members = await redeem_flow_service.chatgpt_service.get_members(
                    token, team.account_id, db, identifier=team.email, team_id=team.id
                )
                invites = await redeem_flow_service.chatgpt_service.get_invites(
                    token, team.account_id, db, identifier=team.email, team_id=team.id
                )
            except Exception:
                await db.rollback()
                raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="远端核对失败，未释放席位。")

            if not members.get("success") or not invites.get("success"):
                await db.rollback()
                raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="远端成员或邀请列表读取失败，未释放席位。")
            if not isinstance(members.get("members"), list) or not isinstance(invites.get("items"), list) or not all(
                isinstance(item, dict) for item in members["members"] + invites["items"]
            ):
                await db.rollback()
                raise HTTPException(status_code=502, detail="远端列表格式无效，未释放席位。")
            if _remote_contains_email(members.get("members"), attempt.email) or _remote_contains_email(
                invites.get("items"), attempt.email, invite=True
            ):
                await db.rollback()
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="远端仍存在该邮箱的成员或邀请，不能释放席位。")

            # 远端检查期间可能发生并发处理；最终删除和重新计数基于新读取的行。
            attempt = await _locked_attempt(db, attempt_id)
            if attempt is None:
                await db.rollback()
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="该待核对邀请已被处理")
            if attempt.status not in {"sending", "unknown"}:
                await db.rollback()
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该邀请状态已变化，不能释放席位。")

            team_result = await db.execute(select(Team).where(Team.id == attempt.team_id).with_for_update())
            team = team_result.scalar_one_or_none()
            if team is None or team.pool_type != attempt.pool_type:
                await db.rollback()
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="目标 Team 不存在或兑换池不匹配，不能人工释放席位。")
            await db.delete(attempt)
            team_service = redeem_flow_service.team_service
            joined_emails = {
                normalized for member in members["members"]
                if (normalized := team_service._normalize_member_email(member.get("email")))
            }
            pending_invites = team_service._filter_pending_invites(invites["items"], joined_emails)
            remote_emails = joined_emails | {invite["email_address"] for invite in pending_invites}
            # 旧计数可能已经被同步替换，不能假定它仍包含本次预留而直接减一。
            await team_service._apply_member_count_floor(
                team, len(members["members"]) + len(pending_invites), db,
                observed_emails=remote_emails, preserve_unavailable=True,
            )
            await db.commit()

    return {"success": True, "message": "已确认远端无该邮箱成员或邀请，已释放一次预留席位；未发送新邀请。"}
