"""
质保相关路由
处理用户质保查询请求
"""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies.auth import require_admin
from app.services.warranty import warranty_service
from app.dependencies.rate_limit import client_identity, limit_public_request

router = APIRouter(
    prefix="/warranty",
    tags=["warranty"]
)


def _client_ip(request: Request) -> str:
    return client_identity(request)


class WarrantyCheckRequest(BaseModel):
    """质保查询请求"""
    email: Optional[EmailStr] = None
    code: Optional[str] = Field(None, max_length=128)


class WarrantyCheckRecord(BaseModel):
    """质保查询单条记录"""
    code: str
    has_warranty: bool
    warranty_valid: bool
    warranty_expires_at: Optional[str]
    status: str
    used_at: Optional[str]
    team_id: Optional[int]
    team_name: Optional[str]
    team_status: Optional[str]
    team_expires_at: Optional[str]
    email: Optional[str] = None
    device_code_auth_enabled: bool = False
    remaining_warranty_days: Optional[int] = None
    auto_kick_enabled: bool = False
    renewal_reminder_days: Optional[int] = None
    should_show_renewal_reminder: bool = False


class WarrantyCheckResponse(BaseModel):
    """质保查询响应"""
    success: bool
    has_warranty: bool
    warranty_valid: bool
    warranty_expires_at: Optional[str]
    banned_teams: list
    can_reuse: bool
    original_code: Optional[str]
    records: list[WarrantyCheckRecord] = []
    message: Optional[str]
    error: Optional[str]


@router.post("/check", response_model=WarrantyCheckResponse)
async def check_warranty(
    request: WarrantyCheckRequest,
    http_request: Request,
    db_session: AsyncSession = Depends(get_db)
):
    """
    检查质保状态
    
    用户必须同时提供原兑换邮箱和兑换码查询质保状态
    """
    try:
        if not request.email or not request.code or not request.code.strip():
            raise HTTPException(
                status_code=400,
                detail="必须同时提供邮箱和兑换码"
            )

        # 同一 IP 60 秒内最多 30 次（含探测、刷新、续期前置查询），
        # 阻止攻击者用同一台机器随机切邮箱嗅探用户。
        await limit_public_request(
            http_request, db_session, "warranty",
            subject=f"{str(request.email).strip().lower()}\0{request.code.strip()}",
        )
        
        # 调用质保服务
        result = await warranty_service.check_warranty_status(
            db_session,
            email=request.email,
            code=request.code
        )
        
        if not result["success"]:
            error_message = result.get("error", "查询失败")
            status_code = 500
            if "查询太频繁" in error_message:
                status_code = 429
            elif "必须提供" in error_message or "未找到" in error_message:
                status_code = 400
            raise HTTPException(
                status_code=status_code,
                detail=error_message
            )
        
        return WarrantyCheckResponse(
            success=True,
            has_warranty=result.get("has_warranty", False),
            warranty_valid=result.get("warranty_valid", False),
            warranty_expires_at=result.get("warranty_expires_at"),
            banned_teams=result.get("banned_teams", []),
            can_reuse=result.get("can_reuse", False),
            original_code=result.get("original_code"),
            records=result.get("records", []),
            message=result.get("message"),
            error=None
        )
        
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=500,
            detail="查询质保状态失败，请稍后重试"
        )


class WarrantyRenewalRequest(BaseModel):
    """用户提交续期请求"""
    email: EmailStr
    code: str = Field(..., min_length=1, max_length=128)
    team_id: Optional[int] = None
    source: Optional[str] = Field(None, max_length=100)


class EnableDeviceAuthRequest(BaseModel):
    """开启设备身份验证请求"""
    team_id: int


@router.post("/renewal-request")
async def create_warranty_renewal_request(
    request: WarrantyRenewalRequest,
    http_request: Request,
    db_session: AsyncSession = Depends(get_db)
):
    """提交质保续期请求。"""
    try:
        # 同一 IP 60 秒内最多 5 次提交。配合 service 层的归属校验，确保攻击者
        # 即使猜中了 (email, code) 也无法在短时间内灌爆管理员待办列表。
        await limit_public_request(
            http_request, db_session, "renewal",
            subject=f"{str(request.email).strip().lower()}\0{request.code.strip()}",
        )

        result = await warranty_service.create_renewal_request(
            db_session,
            email=request.email,
            code=request.code,
            team_id=request.team_id,
        )
        if not result.get("success"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="无法提交续期申请，请核对原兑换邮箱和质保兑换码",
            )
        return result
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="提交续期请求失败，请稍后重试"
        )


@router.post("/enable-device-auth")
async def enable_device_auth(
    request: EnableDeviceAuthRequest,
    db_session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_admin)
):
    """
    仅管理员可开启设备身份验证
    """
    from app.services.team import team_service

    try:
        res = await team_service.enable_device_code_auth(request.team_id, db_session)
        
        if not res.get("success"):
            raise HTTPException(
                status_code=500,
                detail=res.get("error", "开启失败")
            )
            
        return {"success": True, "message": "设备代码身份验证开启成功"}
        
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=500,
            detail="开启失败，请稍后重试"
        )
