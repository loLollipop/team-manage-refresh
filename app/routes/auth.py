"""
认证路由
处理管理员登录和登出
"""
import logging
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, status, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.services.auth import auth_service
from app.dependencies.auth import get_current_user, optional_user
from app.dependencies.rate_limit import client_identity, limit_login, limit_password_change

logger = logging.getLogger(__name__)


def _client_key(request: Request) -> str:
    return client_identity(request)

# 创建路由器
router = APIRouter(
    prefix="/auth",
    tags=["auth"]
)


# 请求模型
class LoginRequest(BaseModel):
    """登录请求"""
    password: str = Field(..., description="管理员密码", min_length=1, max_length=1024)


class ChangePasswordRequest(BaseModel):
    """修改密码请求"""
    old_password: str = Field(..., description="旧密码", min_length=1, max_length=1024)
    new_password: str = Field(..., description="新密码", min_length=12, max_length=1024)


# 响应模型
class LoginResponse(BaseModel):
    """登录响应"""
    success: bool
    message: Optional[str] = None
    error: Optional[str] = None


class LogoutResponse(BaseModel):
    """登出响应"""
    success: bool
    message: str


class ChangePasswordResponse(BaseModel):
    """修改密码响应"""
    success: bool
    message: Optional[str] = None
    error: Optional[str] = None


@router.post("/login", response_model=LoginResponse)
async def login(
    request: Request,
    login_data: LoginRequest,
    db: AsyncSession = Depends(get_db)
):
    """
    管理员登录

    Args:
        request: FastAPI Request 对象
        login_data: 登录数据
        db: 数据库会话

    Returns:
        登录结果
    """
    try:
        ip = _client_key(request)
        logger.info(f"管理员登录请求 (ip={ip})")

        await limit_login(request, db)

        # 验证密码
        result = await auth_service.verify_admin_login(
            login_data.password,
            db
        )

        if not result["success"]:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="密码错误或登录暂不可用"
            )

        # 设置 Session
        request.session["user"] = {
            "username": "admin",
            "is_admin": True
        }
        request.session["auth_session_version"] = result["session_version"]

        logger.info("管理员登录成功，Session 已创建")

        return LoginResponse(
            success=True,
            message="登录成功",
            error=None
        )

    except HTTPException:
        raise
    except Exception:
        logger.exception("登录失败")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="登录失败，请稍后重试"
        )


@router.post("/logout", response_model=LogoutResponse)
async def logout(request: Request):
    """
    管理员登出

    Args:
        request: FastAPI Request 对象

    Returns:
        登出结果
    """
    try:
        # 清除 Session
        request.session.clear()

        logger.info("管理员登出成功")

        return LogoutResponse(
            success=True,
            message="登出成功"
        )

    except Exception:
        logger.exception("登出失败")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="登出失败，请稍后重试"
        )


@router.post("/change-password", response_model=ChangePasswordResponse)
async def change_password(
    request: Request,
    password_data: ChangePasswordRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    """
    修改管理员密码

    Args:
        request: FastAPI Request 对象
        password_data: 密码数据
        db: 数据库会话
        current_user: 当前用户（需要登录）

    Returns:
        修改结果
    """
    try:
        logger.info("管理员修改密码请求")
        await limit_password_change(request, db)

        # 修改密码
        result = await auth_service.change_admin_password(
            password_data.old_password,
            password_data.new_password,
            db
        )

        if not result["success"]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=result["error"]
            )

        # 清除 Session，要求重新登录
        request.session.clear()

        logger.info("管理员密码修改成功")

        return ChangePasswordResponse(
            success=True,
            message="密码修改成功，请重新登录",
            error=None
        )

    except HTTPException:
        raise
    except Exception:
        logger.exception("修改密码失败")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="修改密码失败，请稍后重试"
        )


@router.get("/status")
async def get_auth_status(
    request: Request,
    current_user: Optional[dict] = Depends(optional_user),
):
    """
    获取认证状态

    Args:
        request: FastAPI Request 对象

    Returns:
        认证状态
    """
    return {
        "authenticated": current_user is not None,
        "user": current_user
    }
