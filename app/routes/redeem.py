"""
兑换路由
处理用户兑换码验证和加入 Team 的请求
"""
import logging
from fastapi import APIRouter, Depends, HTTPException, status, Request
from pydantic import BaseModel, EmailStr, Field
from typing import Optional, List, Dict, Any
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.services.redeem_flow import redeem_flow_service
from app.dependencies.rate_limit import limit_public_request

logger = logging.getLogger(__name__)
_UNAVAILABLE_CODE_MESSAGE = "兑换码不可用，请核对输入；如已兑换，请使用原邮箱和兑换码查询质保"

# 创建路由器
router = APIRouter(
    prefix="/redeem",
    tags=["redeem"]
)


# 请求模型
class VerifyCodeRequest(BaseModel):
    """验证兑换码请求"""
    code: str = Field(..., description="兑换码", min_length=1, max_length=128)


class RedeemRequest(BaseModel):
    """兑换请求"""
    email: EmailStr = Field(..., description="用户邮箱")
    code: str = Field(..., description="兑换码", min_length=1, max_length=128)
    team_id: Optional[int] = Field(None, description="Team ID (可选，不提供则自动选择)")


# 响应模型
class TeamInfo(BaseModel):
    """Team 信息"""
    id: int
    team_name: str
    current_members: int
    max_members: int
    expires_at: Optional[str]
    subscription_plan: Optional[str]


class VerifyCodeResponse(BaseModel):
    """验证兑换码响应"""
    success: bool
    valid: bool
    reason: Optional[str] = None
    teams: List[TeamInfo] = []
    error: Optional[str] = None


class RedeemResponse(BaseModel):
    """兑换响应"""
    success: bool
    message: Optional[str] = None
    team_info: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


@router.post("/verify", response_model=VerifyCodeResponse)
async def verify_code(
    request: VerifyCodeRequest,
    http_request: Request,
    db: AsyncSession = Depends(get_db)
):
    """
    验证兑换码并返回可用 Team 列表

    Args:
        request: 验证请求
        db: 数据库会话

    Returns:
        验证结果和可用 Team 列表
    """
    try:
        await limit_public_request(http_request, db, "verify")
        logger.info("验证兑换码请求")

        result = await redeem_flow_service.verify_code_and_get_teams(
            request.code,
            db
        )

        if not result["success"]:
            # success=False 代表发生了可预期的业务错误（如未找到可用 Team），
            # 并非服务器内部异常；返回 400 更能反映真实语义，便于前端友好提示。
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=result["error"]
            )

        return VerifyCodeResponse(
            success=result.get("success", False),
            valid=result.get("valid", False),
            reason=result.get("reason") if result.get("valid") else _UNAVAILABLE_CODE_MESSAGE,
            teams=[TeamInfo(**team) for team in result.get("teams", [])],
            error=result.get("error")
        )

    except HTTPException:
        raise
    except Exception:
        logger.exception("验证兑换码失败")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="验证失败，请稍后重试"
        )


@router.post("/confirm", response_model=RedeemResponse)
async def confirm_redeem(
    request: RedeemRequest,
    http_request: Request,
    db: AsyncSession = Depends(get_db)
):
    """
    确认兑换并加入 Team

    Args:
        request: 兑换请求
        db: 数据库会话

    Returns:
        兑换结果
    """
    try:
        await limit_public_request(
            http_request, db, "confirm",
            subject=f"{str(request.email).strip().lower()}\0{request.code.strip()}",
        )
        logger.info(f"兑换请求: {request.email} -> Team {request.team_id}")

        result = await redeem_flow_service.redeem_and_join_team(
            request.email,
            request.code,
            request.team_id,
            db
        )

        if not result["success"]:
            # 根据错误类型返回不同的状态码
            error_msg = result.get("error") or "未知原因"
            if any(term in error_msg for term in (
                "兑换码不存在", "兑换码已使用", "兑换码已被使用", "兑换码已过期",
                "兑换码已失效", "兑换码次数已用完",
            )):
                raise HTTPException(status_code=400, detail=_UNAVAILABLE_CODE_MESSAGE)
            if any(kw in error_msg for kw in ["不存在", "已使用", "已过期", "截止时间", "已满", "席位", "质保", "无效", "失效", "maximum number of seats", "当前兑换码不会被消耗", "请选择其他 Team", "已加入所有可用 Team", "没有新的可用 Team", "没有可用的 Team"]):
                status_code = status.HTTP_400_BAD_REQUEST
                if any(kw in error_msg for kw in ["已满", "席位", "maximum number of seats", "当前兑换码不会被消耗", "请选择其他 Team", "已加入所有可用 Team", "没有新的可用 Team", "没有可用的 Team"]):
                    status_code = status.HTTP_409_CONFLICT
                raise HTTPException(
                    status_code=status_code,
                    detail=error_msg
                )
            else:
                # 默认系统内部错误
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=error_msg
                )

        return RedeemResponse(
            success=result.get("success", False),
            message=result.get("message"),
            team_info=result.get("team_info"),
            error=result.get("error")
        )

    except HTTPException:
        raise
    except Exception:
        logger.exception("兑换失败")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="兑换失败，请稍后重试"
        )
