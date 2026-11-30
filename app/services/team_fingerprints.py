"""Browser presets and stable, account-scoped TLS extension permutations."""
import hashlib
import hmac
import json
import math
import re
import secrets

from curl_cffi import CurlOpt
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.settings import settings_service


FINGERPRINT_SETTING_KEY = "browser_fingerprint_config"
DEFAULT_FINGERPRINT_PROFILE = "chrome110"
FINGERPRINT_PRESETS = ("chrome110", "chrome124", "chrome136", "firefox135", "safari184")

# Versioned extension order, verified against curl-cffi 0.17.0's chrome136.
# Do not change this v1 set/base: persisted seeds must reproduce the same TLS profile.
CUSTOM_FINGERPRINT_BASE = "chrome136"
CUSTOM_TLS_EXTENSIONS = (0, 5, 10, 11, 13, 16, 18, 23, 27, 35, 43, 45, 51, 17613, 65037, 65281)
CUSTOM_FINGERPRINT_SPACE = math.factorial(len(CUSTOM_TLS_EXTENSIONS))
CUSTOM_FINGERPRINT_PATTERN = re.compile(r"tls-v1-([0-9a-f]{12})")


def build_fingerprint_options(profile: str) -> dict:
    """Decode the profile into options that change real ClientHello bytes."""
    if profile in FINGERPRINT_PRESETS:
        return {"impersonate": profile}
    match = CUSTOM_FINGERPRINT_PATTERN.fullmatch(profile)
    if not match or int(match[1], 16) >= CUSTOM_FINGERPRINT_SPACE:
        raise ValueError("不支持的浏览器指纹")
    rank = int(match[1], 16)
    remaining = list(CUSTOM_TLS_EXTENSIONS)
    extensions = []
    while remaining:
        index, rank = divmod(rank, math.factorial(len(remaining) - 1))
        extensions.append(remaining.pop(index))
    return {
        "impersonate": CUSTOM_FINGERPRINT_BASE,
        "curl_options": {
            CurlOpt.SSL_PERMUTE_EXTENSIONS: 0,
            CurlOpt.TLS_EXTENSION_ORDER: "-".join(map(str, extensions)),
        },
    }


def identity_digest(identifier: str) -> str:
    """Return a non-secret identity label; never embed Token fragments."""
    return hashlib.sha256(identifier.strip().lower().encode("utf-8")).hexdigest()


def resolve_fingerprint_profile(config: dict, identifier: str) -> str:
    if config["mode"] == "fixed":
        return config["profile"]
    # A first RT/ST exchange can precede discovering the account email.
    if "@" not in identifier:
        return DEFAULT_FINGERPRINT_PROFILE
    digest = hmac.new(
        bytes.fromhex(config["seed"]),
        identifier.strip().lower().encode("utf-8"),
        hashlib.sha256,
    ).digest()
    rank = int.from_bytes(digest, "big") % CUSTOM_FINGERPRINT_SPACE
    return f"tls-v1-{rank:012x}"


async def get_fingerprint_config(session: AsyncSession) -> dict:
    # Bypass the 30-second settings cache: another worker's save applies next call.
    raw = await settings_service.get_setting(session, FINGERPRINT_SETTING_KEY, use_cache=False)
    if raw is None:
        return {"mode": "fixed", "profile": DEFAULT_FINGERPRINT_PROFILE, "seed": None}
    config = json.loads(raw)
    if config.get("mode") not in ("fixed", "random") or config.get("profile") not in FINGERPRINT_PRESETS:
        raise ValueError("已保存的指纹配置无效")
    seed = config.get("seed")
    if (seed is not None and not re.fullmatch(r"[0-9a-f]{64}", seed)) or (
        config["mode"] == "random" and seed is None
    ):
        raise ValueError("已保存的指纹种子无效")
    return {"mode": config["mode"], "profile": config["profile"], "seed": seed}


async def save_fingerprint_config(session: AsyncSession, mode: str, profile: str) -> bool:
    """Save atomically, retaining the random allocation when switching modes."""
    if mode not in ("fixed", "random") or profile not in FINGERPRINT_PRESETS:
        raise ValueError("请选择受支持的指纹模式和浏览器预设")
    current = await get_fingerprint_config(session)
    updated = {**current, "mode": mode, "profile": profile}
    if mode == "random" and updated["seed"] is None:
        updated["seed"] = secrets.token_hex(32)
    if updated == current:
        return False
    if not await settings_service.update_setting(
        session, FINGERPRINT_SETTING_KEY, json.dumps(updated, separators=(",", ":"))
    ):
        raise RuntimeError("保存指纹配置失败")
    return True
