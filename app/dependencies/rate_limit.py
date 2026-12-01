"""在业务查询和密码计算前执行共享限流，不采信客户端转发头。"""
from ipaddress import ip_address, ip_network

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.rate_limit import RateLimitRule, enforce_rate_limits


def client_identity(request: Request) -> str:
    peer = request.client.host if request.client else None
    if not peer:
        return "unknown"
    try:
        address = ip_address(peer)
        if address.version == 6:
            if address.ipv4_mapped:
                return str(address.ipv4_mapped)
            # 防止在同一 IPv6 网段轮换地址刷新配额。
            return str(ip_network(f"{address}/64", strict=False))
        return str(address)
    except ValueError:
        return str(peer).strip().lower() or "unknown"


async def limit_login(request: Request, db: AsyncSession) -> None:
    await enforce_rate_limits(db, [
        RateLimitRule("login:source", client_identity(request), 10, 900),
        RateLimitRule("login:global", "admin", 30, 60),
    ])


async def limit_api_key(request: Request, db: AsyncSession) -> None:
    await enforce_rate_limits(db, [
        RateLimitRule("api-key:source", client_identity(request), 60, 60),
        RateLimitRule("api-key:global", "admin", 600, 60),
    ])


async def limit_password_change(request: Request, db: AsyncSession) -> None:
    await enforce_rate_limits(db, [
        RateLimitRule("password-change", "admin", 10, 900),
    ])


async def limit_public_request(
    request: Request, db: AsyncSession, action: str, *, subject: str | None = None
) -> None:
    maximum = {"verify": 30, "confirm": 10, "warranty": 30, "renewal": 5}[action]
    source = client_identity(request)
    rules = [
        RateLimitRule("public:source", source, 60, 60),
        RateLimitRule(f"public:{action}", source, maximum, 60),
        RateLimitRule("public:global", "all", 300, 60),
    ]
    if action in {"confirm", "warranty", "renewal"}:
        rules.append(RateLimitRule(f"public:{action}:global", "all", 60 if action == "warranty" else 30, 60))
    if subject:
        rules.append(RateLimitRule(
            f"public:{action}:subject", subject,
            1 if action == "warranty" else 3, 30 if action == "warranty" else 60,
        ))
    await enforce_rate_limits(db, rules)
