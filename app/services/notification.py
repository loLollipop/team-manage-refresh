import logging
import httpx
import asyncio
import hashlib
import json
import time
from typing import Optional, Any, Dict
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import delete, select
from app.models import Setting
from app.services.settings import settings_service
from app.services.team import team_service
from app.database import AsyncSessionLocal
from app.utils.proxy import build_httpx_proxy

logger = logging.getLogger(__name__)


# The application currently runs a single process.  This lock deliberately
# belongs to the module (rather than a NotificationService instance), because
# redemption creates calls through the global instance while scheduled jobs may
# create/use another instance.
_low_stock_notification_lock = asyncio.Lock()
_LOW_STOCK_STATE_PREFIX = "low_stock_notification_v1_"
_RETRY_COOLDOWN_SECONDS = 60

class NotificationService:
    """通知服务类"""

    async def _get_webhook_config(self, db_session: AsyncSession) -> Dict[str, str]:
        # 一次读取目标和两类凭据，避免混用缓存中的旧目标/旧密钥。
        result = await db_session.execute(select(Setting.key, Setting.value).where(
            Setting.key.in_(("webhook_url", "low_stock_threshold", "api_key", "webhook_secret"))
        ))
        return dict(result.all())

    @staticmethod
    def _state_key(webhook_url: str, threshold: int, webhook_secret: Optional[str]) -> str:
        """Return a non-secret, configuration-specific key for alert state."""
        fingerprint_source = "\x00".join((webhook_url, str(threshold), webhook_secret or ""))
        fingerprint = hashlib.sha256(fingerprint_source.encode("utf-8")).hexdigest()
        return f"{_LOW_STOCK_STATE_PREFIX}{fingerprint[:32]}"

    @staticmethod
    def _decode_state(raw_value: Optional[str]) -> Dict[str, Any]:
        if not raw_value:
            return {}
        try:
            decoded = json.loads(raw_value)
            return decoded if isinstance(decoded, dict) else {}
        except (TypeError, ValueError):
            return {}

    async def _read_state(self, db_session: AsyncSession, state_key: str) -> Dict[str, Any]:
        """读取失败由调用者停止本轮，避免丢失去重状态后重复补货。"""
        value = await db_session.scalar(select(Setting.value).where(Setting.key == state_key))
        return self._decode_state(value)

    async def _clear_state(self, db_session: AsyncSession, state_key: str) -> None:
        try:
            await db_session.execute(delete(Setting).where(Setting.key == state_key))
            await db_session.commit()
        except Exception:
            await db_session.rollback()
            logger.warning("无法重置库存预警状态")

    async def _store_state(self, state_key: str, state: Dict[str, Any]) -> bool:
        """用独立短事务保存状态，网络请求期间不持有写锁。"""
        try:
            async with AsyncSessionLocal() as db_session:
                setting = await db_session.scalar(
                    select(Setting).where(Setting.key == state_key)
                )
                value = json.dumps(state, separators=(",", ":"), sort_keys=True)
                if setting is None:
                    db_session.add(Setting(
                        key=state_key,
                        value=value,
                        description="低库存预警发送状态",
                    ))
                else:
                    setting.value = value
                await db_session.commit()
                return True
        except Exception:
            logger.warning("无法保存库存预警状态")
            return False

    async def _record_delivery_failure(self, state_key: str) -> None:
        await self._store_state(
            state_key,
            {"status": "retry", "retry_after": time.time() + _RETRY_COOLDOWN_SECONDS},
        )

    async def check_and_notify_low_stock(self) -> bool:
        """
        检查库存（车位）并发送通知
        使用独立的数据库会话以支持异步后台任务
        """
        async with _low_stock_notification_lock:
            try:
                # 1. 获取配置
                async with AsyncSessionLocal() as db_session:
                    config = await self._get_webhook_config(db_session)
                    webhook_url = config.get("webhook_url")
                    if not webhook_url:
                        return False

                    threshold_str = config.get("low_stock_threshold", "10")
                    api_key = config.get("api_key")
                    webhook_secret = config.get("webhook_secret")
                    proxy_config = await settings_service.get_proxy_config(db_session)

                    # 旧版本曾把管理员 API Key 原样发给第三方 Webhook。历史上两者
                    # 相同的配置也不能继续外发，避免在升级后继续泄露管理员凭据。
                    if webhook_secret and api_key and webhook_secret == api_key:
                        logger.error("Webhook 密钥与管理员 API Key 相同，已拒绝发送通知")
                        return False

                    try:
                        threshold = max(0, int(threshold_str))
                    except (ValueError, TypeError):
                        threshold = 10

                    # 2. 检查可用车位 (作为预警指标)
                    available_seats = await team_service.get_total_available_seats(db_session, raise_on_error=True)
                    logger.info("库存检查 - 当前总可用车位: %s, 触发阈值: %s", available_seats, threshold)

                    state_key = self._state_key(webhook_url, threshold, webhook_secret)
                    if available_seats > threshold:
                        # A recovery arms the next low-stock transition.
                        await self._clear_state(db_session, state_key)
                        return False

                    state = await self._read_state(db_session, state_key)
                    if state.get("status") == "sent":
                        return False
                    retry_after = state.get("retry_after")
                    if isinstance(retry_after, (int, float)) and retry_after > time.time():
                        return False

                    # End the database read transaction before doing network I/O.
                    # The module lock still protects the decision/send/update sequence.
                    await db_session.rollback()

                # 在外发前保存有限重试期限。持久化失败时不发送，取消/崩溃后也
                # 不会留下永久 sending 状态或立即连续发送。
                if not await self._store_state(state_key, {
                    "status": "retry", "retry_after": time.time() + _RETRY_COOLDOWN_SECONDS,
                }):
                    return False
                proxy = proxy_config.get("proxy") if proxy_config.get("enabled") else None
                try:
                    sent = await self.send_webhook_notification(
                        webhook_url, available_seats, threshold, webhook_secret, proxy
                    )
                except asyncio.CancelledError:
                    # A cancelled request must not leave a durable "sending" state.
                    await self._record_delivery_failure(state_key)
                    raise

                if sent:
                    await self._store_state(state_key, {"status": "sent"})
                    return True

                await self._record_delivery_failure(state_key)
                return False

            except Exception:
                logger.error("检查库存并通知失败，本轮已停止")
                return False

    async def send_webhook_notification(
        self,
        url: str,
        available_seats: int,
        threshold: int,
        webhook_secret: Optional[str] = None,
        proxy: Optional[str] = None,
    ) -> bool:
        """
        发送 Webhook 通知
        """
        try:
            payload = {
                "event": "low_stock",
                "current_seats": available_seats,
                "threshold": threshold,
                "message": f"库存不足预警：系统总可用车位仅剩 {available_seats}，已低于预警阈值 {threshold}，请及时补货导入新账号。"
            }
            
            headers = {}
            if webhook_secret:
                headers["X-API-Key"] = webhook_secret
                
            async with httpx.AsyncClient(
                timeout=10.0,
                proxy=build_httpx_proxy(proxy),
            ) as client:
                response = await client.post(url, json=payload, headers=headers)
                response.raise_for_status()
            logger.info("Webhook 通知发送成功")
            return True
        except Exception:
            # HTTP client exception strings may include a webhook URL whose
            # path/query is commonly used as a receiver credential.
            logger.error("发送 Webhook 通知失败")
            return False

# 创建全局实例
notification_service = NotificationService()
