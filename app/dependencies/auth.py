"""
认证依赖
用于保护需要认证的路由
"""
import hmac
import logging
from fastapi import Request, HTTPException, status

logger = logging.getLogger(__name__)


async def _get_valid_session_user(request: Request) -> dict | None:
    """从共享数据库核验 Cookie 中的会话版本，错误时一律拒绝。"""
    user = request.session.get("user")
    session_version = request.session.get("auth_session_version")
    if not isinstance(user, dict) or not isinstance(session_version, str):
        return None

    from app.database import AsyncSessionLocal
    from app.services.auth import auth_service

    try:
        async with AsyncSessionLocal() as db:
            if await auth_service.is_admin_session_version_current(session_version, db):
                return user
    except Exception:
        # 认证依赖必须 fail closed；同时避免把数据库细节暴露给客户端。
        logger.exception("校验管理员会话版本失败")
    return None


async def get_current_user(request: Request) -> dict:
    """
    获取当前登录用户
    从 Session 中获取用户信息

    Args:
        request: FastAPI Request 对象

    Returns:
        用户信息字典

    Raises:
        HTTPException: 如果未登录
    """
    user = await _get_valid_session_user(request)

    if not user:
        logger.warning("未登录用户尝试访问受保护资源")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="未登录"
        )

    return user


async def require_admin(request: Request) -> dict:
    """
    要求管理员权限
    检查用户是否已登录且具有管理员权限, 或者提供有效的 X-API-Key
    """
    # 1. 首先尝试 Session 认证
    user = await _get_valid_session_user(request)
    if user and user.get("is_admin"):
        return user

    # 2. 如果 Session 不行，尝试 Header 认证 (X-API-Key)
    api_key_header = request.headers.get("X-API-Key")
    if api_key_header:
        from app.database import AsyncSessionLocal
        from app.dependencies.rate_limit import limit_api_key
        from app.models import Setting
        from sqlalchemy import select
        
        async with AsyncSessionLocal() as db:
            await limit_api_key(request, db)
            # 凭据轮换必须立即生效，不能接受其他 worker 缓存中的旧 Key。
            api_key = await db.scalar(select(Setting.value).where(Setting.key == "api_key"))
            if api_key and len(api_key_header) <= 1024 and hmac.compare_digest(
                api_key_header.encode("utf-8"), str(api_key).encode("utf-8")
            ):
                return {"username": "api_user", "is_admin": True}

    # 3. 都没有权限
    logger.warning("认证失败: 未登录或 API Key 错误")
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="未登录或 API Key 无效"
    )


async def optional_user(request: Request) -> dict | None:
    """
    可选的用户信息
    如果已登录则返回用户信息，否则返回 None

    Args:
        request: FastAPI Request 对象

    Returns:
        用户信息字典或 None
    """
    return await _get_valid_session_user(request)
