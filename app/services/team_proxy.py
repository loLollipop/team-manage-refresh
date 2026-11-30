"""Email-scoped encrypted proxies; request resolution never commits."""
from typing import Optional
from urllib.parse import urlparse, urlunparse

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Team
from app.services.encryption import encryption_service
from app.services.settings import settings_service
from app.utils.proxy import mask_proxy_url, normalize_proxy_url


ProxyRow = tuple[int, str, Optional[str]]


def normalize_proxy_email(email: str) -> str:
    return email.strip().lower()


async def _email_proxy_rows(session: AsyncSession, email: str) -> list[ProxyRow]:
    # Python's strip/lower matches fingerprint identities, including tabs/Unicode.
    # SQLite's built-in trim/lower does not implement the same normalization.
    normalized = normalize_proxy_email(email)
    rows = (await session.execute(
        select(Team.id, Team.email, Team.proxy_url_encrypted).order_by(Team.id)
    )).all()
    return [(row.id, row.email, row.proxy_url_encrypted) for row in rows
            if normalize_proxy_email(row.email) == normalized]


def _configured_ciphertext(rows: list[ProxyRow]) -> Optional[str]:
    return next((row[2] for row in rows if row[2] is not None), None)


async def get_email_proxy_ciphertext(session: AsyncSession, email: str) -> Optional[str]:
    """Lowest configured Team ID wins for legacy conflicts; do not write on read."""
    return _configured_ciphertext(await _email_proxy_rows(session, email))


async def _team_proxy_rows(session: AsyncSession, team_id: int) -> tuple[str, list[ProxyRow]]:
    row = (await session.execute(select(Team.email).where(Team.id == team_id))).one_or_none()
    if row is None:
        raise ValueError("Team 不存在")
    return row[0], await _email_proxy_rows(session, row[0])


async def get_team_proxy_override(session: AsyncSession, team_id: int) -> Optional[str]:
    _, rows = await _team_proxy_rows(session, team_id)
    ciphertext = _configured_ciphertext(rows)
    return encryption_service.decrypt_token(ciphertext) if ciphertext is not None else None


async def preserve_email_proxy_for_siblings(session: AsyncSession, team: Team) -> None:
    """Keep the old email's proxy when a source Team leaves; caller owns commit."""
    rows = await _email_proxy_rows(session, team.email)
    ciphertext = _configured_ciphertext(rows)
    sibling_ids = [row[0] for row in rows if row[0] != team.id and row[2] != ciphertext]
    if ciphertext is not None and sibling_ids:
        await session.execute(update(Team).where(Team.id.in_(sibling_ids)).values(proxy_url_encrypted=ciphertext))


async def resolve_proxy_url(session: AsyncSession, team_id: Optional[int] = None) -> Optional[str]:
    if team_id is not None:
        override = await get_team_proxy_override(session, team_id)
        if override:
            return override
    # Read fresh for other workers and avoid a global update closing independent sessions.
    enabled = await settings_service.get_setting(session, "proxy_enabled", "false", use_cache=False)
    if str(enabled).lower() != "true":
        return None
    return normalize_proxy_url(await settings_service.get_setting(session, "proxy", "", use_cache=False))


def masked_proxy_address(proxy: Optional[str]) -> str:
    masked = mask_proxy_url(proxy)
    if not masked:
        return ""
    # Proxy routing only needs the authority; do not echo query/path credentials either.
    return urlunparse(urlparse(masked)._replace(path="", params="", query="", fragment=""))


async def describe_team_proxy(session: AsyncSession, team_id: int) -> dict:
    email, rows = await _team_proxy_rows(session, team_id)
    ciphertext = _configured_ciphertext(rows)
    override = encryption_service.decrypt_token(ciphertext) if ciphertext is not None else None
    effective = override if override else await resolve_proxy_url(session)
    return {
        "team_id": team_id,
        "email": email,
        "same_email_count": len(rows),
        "has_override": override is not None,
        "proxy": masked_proxy_address(override),
        "effective_proxy": masked_proxy_address(effective),
        "source": "team" if override else ("global" if effective else "direct"),
    }


async def save_team_proxy(
    session: AsyncSession, team: Team, proxy: Optional[str], clear: bool = False
) -> bool:
    if clear and str(proxy or "").strip():
        raise ValueError("恢复全局代理时请勿同时填写独立代理")
    rows = await _email_proxy_rows(session, team.email)
    current_ciphertext = _configured_ciphertext(rows)
    if clear:
        ciphertext = None
    else:
        value = normalize_proxy_url(proxy)
        if value is None:
            if current_ciphertext is not None:
                return False
            raise ValueError("请填写独立代理地址；恢复全局请使用“恢复全局代理”按钮")
        current = encryption_service.decrypt_token(current_ciphertext) if current_ciphertext is not None else None
        ciphertext = current_ciphertext if value == current else encryption_service.encrypt_token(value)
    if all(row[2] == ciphertext for row in rows):
        return False
    await session.execute(update(Team).where(Team.id.in_([row[0] for row in rows])).values(proxy_url_encrypted=ciphertext))
    await session.commit()
    return True
