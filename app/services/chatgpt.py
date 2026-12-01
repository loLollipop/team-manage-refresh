"""
ChatGPT API 服务
用于调用 ChatGPT 后端 API,实现 Team 成员管理功能
"""
import asyncio
import base64
import hashlib
import logging
import random
import secrets
import time
from copy import deepcopy
from urllib.parse import urlencode, urlparse
from typing import Optional, Dict, Any, List
from curl_cffi.requests import AsyncSession
from app.config import settings
from app.services.team_proxy import resolve_proxy_url
from app.services.upstream_guard import UpstreamRequestGuard, parse_retry_after
from app.services.team_fingerprints import (
    DEFAULT_FINGERPRINT_PROFILE,
    build_fingerprint_options,
    get_fingerprint_config,
    identity_digest,
    resolve_fingerprint_profile,
)
from sqlalchemy.ext.asyncio import AsyncSession as DBAsyncSession
from app.utils.jwt_parser import JWTParser
from app.utils.proxy import build_curl_cffi_proxies

logger = logging.getLogger(__name__)


class ChatGPTService:
    """ChatGPT API 服务类"""

    BASE_URL = "https://chatgpt.com/backend-api"

    # 重试配置
    MAX_RETRIES = 3
    RETRY_DELAYS = [1, 2, 4]  # 指数退避: 1s, 2s, 4s

    def __init__(self):
        """初始化 ChatGPT API 服务"""
        self.jwt_parser = JWTParser()
        # 会话池：按账号及 Team 隔离，复用连接和 Cookie。
        self._sessions: Dict[str, AsyncSession] = {}
        self._session_profiles: Dict[str, str] = {}
        self._session_proxy_signatures: Dict[str, Optional[str]] = {}
        self._session_lock = asyncio.Lock()
        self._session_users: Dict[int, int] = {}
        self._retired_sessions: Dict[int, AsyncSession] = {}
        self._request_guard = UpstreamRequestGuard()
        self._refresh_guard = UpstreamRequestGuard()
        self._refresh_results: Dict[str, tuple] = {}
        self.proxy: Optional[str] = None

    async def _get_proxy_config(
        self, db_session: DBAsyncSession, team_id: Optional[int] = None
    ) -> Optional[str]:
        """
        获取代理配置
        """
        return await resolve_proxy_url(db_session, team_id)

    async def _create_session(
        self, db_session: DBAsyncSession, profile: str = DEFAULT_FINGERPRINT_PROFILE,
        team_id: Optional[int] = None,
    ) -> AsyncSession:
        """
        创建 HTTP 会话
        """
        proxy = await self._get_proxy_config(db_session, team_id)
        return self._build_session(profile, proxy)

    def _build_session(self, profile: str, proxy: Optional[str]) -> AsyncSession:

        proxies = build_curl_cffi_proxies(proxy)
        if proxies:
            normalized_proxy = proxies["all"]

            try:
                parsed_proxy = urlparse(normalized_proxy)
                proxy_scheme = parsed_proxy.scheme or "unknown"
                proxy_host = parsed_proxy.hostname or ""
                proxy_port = parsed_proxy.port
                logger.info(
                    "创建 ChatGPT 会话代理: scheme=%s host=%s port=%s via=all/http/https",
                    proxy_scheme,
                    proxy_host,
                    proxy_port,
                )
            except Exception:
                logger.info("创建 ChatGPT 会话代理: configured")
        else:
            logger.info("创建 ChatGPT 会话代理: disabled")

        ca_file = settings.upstream_ca_file.strip()
        session = AsyncSession(
            **build_fingerprint_options(profile),
            proxies=proxies,
            trust_env=False,
            timeout=30,
            # TLS verification is always enabled. curl_cffi accepts a PEM bundle
            # path here when a deployment needs to trust a private upstream CA.
            verify=ca_file or True,
        )
        return session

    @staticmethod
    def _session_key(identifier: str, team_id: Optional[int] = None) -> str:
        identifier = identifier.strip().lower()
        return f"team:{team_id}:identity:{identity_digest(identifier)}" if team_id is not None else identifier

    @staticmethod
    def _request_error(error: Exception, team_id: Optional[int]) -> str:
        # A proxy client's exception may embed its credential-bearing URL.
        return f"远端请求失败（{type(error).__name__}，代码 {getattr(error, 'code', 0)}）"

    def get_account_cooldown(self, identifier: str) -> Optional[Dict[str, Any]]:
        return self._request_guard.cooldown(identifier)

    async def _get_session(
        self, db_session: DBAsyncSession, identifier: str, team_id: Optional[int] = None
    ) -> AsyncSession:
        """
        根据标识符获取或创建持久会话
        """
        async with self._session_lock:
            config = await get_fingerprint_config(db_session)
            profile = resolve_fingerprint_profile(config, identifier)
            proxy = await self._get_proxy_config(db_session, team_id)
            proxy_signature = hashlib.sha256(proxy.encode()).hexdigest() if proxy else None
            key = self._session_key(identifier, team_id)
            if key in self._sessions and (
                self._session_profiles.get(key) != profile
                or self._session_proxy_signatures.get(key) != proxy_signature
            ):
                await self.clear_session(identifier, team_id=team_id)
            if key not in self._sessions:
                logger.info("为账号标识 %s 创建 HTTP 会话", identity_digest(identifier)[:12])
                self._sessions[key] = self._build_session(profile, proxy)
                self._session_profiles[key] = profile
                self._session_proxy_signatures[key] = proxy_signature
            return self._sessions[key]

    async def _make_request(
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
        json_data: Optional[Dict[str, Any]] = None,
        db_session: Optional[DBAsyncSession] = None,
        identifier: str = "default",
        team_id: Optional[int] = None,
        retry: bool = True,
        form_data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """发送隔离请求；同账号串行，遵守上游冷却，凭据请求不跟随重定向。"""
        supplied = {key.lower(): value for key, value in headers.items()}
        if identifier == "default":
            token = supplied.get("authorization", "").removeprefix("Bearer ")
            email = self.jwt_parser.extract_email(token) if token else None
            identifier = email or (
                f"acc_{supplied['chatgpt-account-id']}"
                if supplied.get("chatgpt-account-id") else identifier
            )
        identifier = identifier.strip().lower()
        request_headers = {"accept": "application/json", "accept-language": "en-US,en;q=0.9"}
        if urlparse(url).hostname == "chatgpt.com":
            request_headers.update({"referer": "https://chatgpt.com/", "origin": "https://chatgpt.com"})
        request_headers.update(supplied)

        async with self._request_guard.serialize(identifier):
            blocked = self.get_account_cooldown(identifier)
            if blocked:
                return blocked
            try:
                session = await self._get_session(db_session, identifier, team_id=team_id)
            except Exception as exc:
                self._request_guard.defer(identifier, 60, status_code=503, reason="会话初始化失败")
                return {"success": False, "status_code": 0, "request_sent": False,
                        "temporary": True, "error": self._request_error(exc, team_id)}
            session_id = id(session)
            self._session_users[session_id] = self._session_users.get(session_id, 0) + 1
            try:
                attempts = self.MAX_RETRIES if retry else 1
                for attempt in range(attempts):
                    try:
                        if attempt:
                            # 有界退避加抖动，避免并发失败后的集中重试。
                            delay = self.RETRY_DELAYS[attempt - 1] + random.uniform(0.5, 1.5)
                            await asyncio.sleep(delay)
                        logger.info("[%s] 发送请求: %s %s (尝试 %s)",
                                    identity_digest(identifier)[:12], method, urlparse(url).path, attempt + 1)
                        options = {"headers": request_headers, "allow_redirects": False}
                        if method == "GET":
                            response = await session.get(url, **options)
                        elif method == "POST":
                            payload = {"data": form_data} if form_data is not None else {"json": json_data}
                            response = await session.post(url, **options, **payload)
                        elif method == "DELETE":
                            response = await session.delete(url, **options, json=json_data)
                        else:
                            raise ValueError(f"不支持的 HTTP 方法: {method}")

                        status = response.status_code
                        response_headers = response.headers
                        content_type = response_headers.get("content-type", "").lower()
                        challenge = response_headers.get("cf-mitigated", "").lower() == "challenge"
                        if challenge or "text/html" in content_type:
                            seconds = max(1800, parse_retry_after(response_headers.get("retry-after"), default=0))
                            self._request_guard.defer(identifier, seconds, status_code=403,
                                                      reason="上游返回验证页面，请人工检查登录状态")
                            return {"success": False, "status_code": status, "temporary": True,
                                    "request_sent": True, "retry_after": seconds,
                                    "error_code": "upstream_challenge",
                                    "outcome_unknown": method == "POST" and (status < 400 or status >= 500),
                                    "error": f"上游返回验证/HTML页面，已暂停该账号请求 {seconds} 秒，请人工检查"}
                        if status == 429 or (status == 503 and response_headers.get("retry-after")):
                            seconds = parse_retry_after(response_headers.get("retry-after"))
                            self._request_guard.defer(identifier, seconds, status_code=status,
                                                      reason="上游限流或暂时不可用")
                            return {"success": False, "status_code": status, "temporary": True,
                                    "request_sent": True, "retry_after": seconds,
                                    "error_code": "upstream_rate_limited",
                                    "error": f"上游暂时限制请求，请在 {seconds} 秒后重试"}

                        if 200 <= status < 300:
                            try:
                                data = {} if status == 204 else response.json()
                            except Exception:
                                self._request_guard.defer(identifier, 60, status_code=503, reason="响应格式异常")
                                return {"success": False, "status_code": status, "temporary": True,
                                        "request_sent": True, "outcome_unknown": method == "POST",
                                        "error_code": "upstream_invalid_response",
                                        "error": "上游响应不是有效 JSON，无法确认操作结果"}
                            return {"success": True, "status_code": status, "data": data, "error": None}
                        if 300 <= status < 400:
                            self._request_guard.defer(identifier, 300, status_code=403, reason="登录状态需要检查")
                            return {"success": False, "status_code": status, "temporary": True,
                                    "request_sent": True, "outcome_unknown": method == "POST",
                                    "error_code": "upstream_redirect",
                                    "error": "上游返回重定向，已停止请求，请检查登录状态"}
                        if 400 <= status < 500:
                            error_msg = response.text[:1024] or f"上游拒绝请求（HTTP {status}）"
                            error_code = None
                            try:
                                data = response.json()
                                if isinstance(data, dict):
                                    info = data.get("error")
                                    error_code = info.get("code") if isinstance(info, dict) else data.get("code") or info
                                    if not isinstance(error_code, str):
                                        error_code = None
                                    error_msg = str(data.get("detail") or data.get("error_description") or info or error_msg)
                            except Exception:
                                # 保留有界纯文本错误，兼容未返回 JSON 的拒绝响应。
                                pass
                            if error_code == "token_invalidated":
                                identity = identity_digest(identifier)
                                self._refresh_results = {key: entry for key, entry in self._refresh_results.items() if entry[1] != identity}
                                await self.clear_session(identifier, team_id=team_id)
                            return {"success": False, "status_code": status, "request_sent": True,
                                    "error": error_msg, "error_code": error_code}
                        if attempt < attempts - 1:
                            continue
                        self._request_guard.defer(identifier, 60, status_code=503, reason="上游服务暂时不可用")
                        return {"success": False, "status_code": status, "temporary": True,
                                "request_sent": True, "error": f"上游服务器错误 {status}，已暂停请求60秒"}
                    except asyncio.CancelledError:
                        # 请求取消可能发生在上游已处理之后，阻止等待者立刻重发。
                        self._request_guard.defer(identifier, 60, status_code=503, reason="请求已中断，结果需要核对")
                        raise
                    except Exception as exc:
                        error = self._request_error(exc, team_id)
                        logger.warning("请求异常: %s", error)
                        if attempt < attempts - 1:
                            continue
                        self._request_guard.defer(identifier, 60, status_code=503, reason="连接失败")
                        return {"success": False, "status_code": 0, "temporary": True,
                                "request_sent": True, "error": error}
                return {"success": False, "status_code": 0, "error": "未知错误"}
            finally:
                remaining = self._session_users[session_id] - 1
                if remaining:
                    self._session_users[session_id] = remaining
                else:
                    self._session_users.pop(session_id, None)
                    retired = self._retired_sessions.pop(session_id, None)
                    if retired is not None:
                        await self._close_session(retired)

    async def send_invite(
        self,
        access_token: str,
        account_id: str,
        email: str,
        db_session: DBAsyncSession,
        identifier: str = "default",
        team_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """发送 Team 邀请"""
        url = f"{self.BASE_URL}/accounts/{account_id}/invites"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {access_token}",
            "chatgpt-account-id": account_id
        }
        json_data = {"email_addresses": [email], "role": "standard-user", "resend_emails": True}
        try:
            result = await self._make_request(
                "POST", url, headers, json_data, db_session, identifier,
                team_id=team_id, retry=False,
            )
        except Exception as exc:
            return {"success": False, "status_code": 0, "outcome_unknown": True,
                    "error": self._request_error(exc, team_id)}

        # An invite POST is not idempotent: once the request leaves this process,
        # retrying after a timeout or 5xx could send a duplicate invitation.  Only
        # report success after the upstream response explicitly names an invite.
        if not result.get("success"):
            result["outcome_unknown"] = result.get("request_sent") is not False and (
                result.get("outcome_unknown", False)
                or result.get("status_code", 0) >= 500
                or result.get("status_code", 0) in (0, 408)
            )
            if not result["outcome_unknown"]:
                result["data"] = {"account_invites": []}
            return result

        data = result.get("data")
        if not isinstance(data, dict):
            return {
                "success": False,
                "status_code": result.get("status_code", 0),
                "error": "邀请响应格式无效，无法确认邀请是否创建",
                "data": {"account_invites": []},
                "outcome_unknown": True,
            }

        account_invites = data.get("account_invites")
        if not isinstance(account_invites, list):
            return {
                "success": False,
                "status_code": result.get("status_code", 0),
                "error": "邀请响应未包含 account_invites，无法确认邀请是否创建",
                "data": {"account_invites": []},
                "outcome_unknown": True,
            }
        if not account_invites:
            return {
                "success": False,
                "status_code": result.get("status_code", 0),
                "error": "上游未创建邀请",
                "data": data,
                "outcome_unknown": False,
            }

        if not all(isinstance(item, dict) for item in account_invites):
            return {"success": False, "status_code": result.get("status_code", 0),
                    "outcome_unknown": True, "error": "邀请响应格式无效，需核对远端状态"}
        target_email = email.strip().lower()
        if not any(
            isinstance(invite.get(field), str) and invite[field].strip().lower() == target_email
            for invite in account_invites for field in ("email", "email_address")
        ):
            return {"success": False, "status_code": result.get("status_code", 0),
                    "outcome_unknown": True, "error": "邀请响应未确认目标邮箱，需核对远端状态"}
        result["outcome_unknown"] = False
        return result

    async def get_members(
        self,
        access_token: str,
        account_id: str,
        db_session: DBAsyncSession,
        identifier: str = "default",
        team_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """获取 Team 成员列表"""
        all_members = []
        offset = 0
        limit = 50
        while True:
            url = f"{self.BASE_URL}/accounts/{account_id}/users?limit={limit}&offset={offset}"
            headers = {"Authorization": f"Bearer {access_token}"}
            result = await self._make_request("GET", url, headers, db_session=db_session, identifier=identifier, team_id=team_id)
            if not result["success"]:
                return {
                    **result,
                    "success": False,
                    "members": [],
                    "total": 0,
                    "error": result["error"],
                    "error_code": result.get("error_code"),
                    "status_code": result.get("status_code"),
                }
            data = result["data"]
            if not isinstance(data, dict) or not isinstance(data.get("items"), list) or not all(
                isinstance(item, dict) for item in data["items"]
            ):
                return {"success": False, "members": [], "total": 0, "error": "成员列表响应格式无效"}
            items = data["items"]
            total = data.get("total", len(items))
            if not isinstance(total, int) or isinstance(total, bool) or total < 0 or (not items and total > len(all_members)):
                return {"success": False, "members": [], "total": 0, "error": "成员列表分页不完整"}
            all_members.extend(items)
            if len(all_members) >= total:
                break
            offset += limit
        return {"success": True, "members": all_members, "total": len(all_members), "error": None}

    async def get_invites(
        self,
        access_token: str,
        account_id: str,
        db_session: DBAsyncSession,
        identifier: str = "default",
        team_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """获取 Team 邀请列表"""
        url = f"{self.BASE_URL}/accounts/{account_id}/invites"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "chatgpt-account-id": account_id
        }
        result = await self._make_request("GET", url, headers, db_session=db_session, identifier=identifier, team_id=team_id)
        if not result["success"]:
            return {
                **result,
                "success": False,
                "items": [],
                "total": 0,
                "error": result["error"],
                "error_code": result.get("error_code"),
                "status_code": result.get("status_code"),
            }
        data = result["data"]
        if not isinstance(data, dict) or not isinstance(data.get("items"), list) or not all(
            isinstance(item, dict) for item in data["items"]
        ):
            return {"success": False, "items": [], "total": 0, "error": "邀请列表响应格式无效"}
        items = data["items"]
        return {"success": True, "items": items, "total": len(items), "error": None}

    async def delete_invite(
        self,
        access_token: str,
        account_id: str,
        email: str,
        db_session: DBAsyncSession,
        identifier: str = "default",
        team_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """撤回邀请"""
        url = f"{self.BASE_URL}/accounts/{account_id}/invites"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {access_token}",
            "chatgpt-account-id": account_id
        }
        json_data = {"email_address": email}
        return await self._make_request("DELETE", url, headers, json_data, db_session, identifier, team_id=team_id)

    async def delete_member(
        self,
        access_token: str,
        account_id: str,
        user_id: str,
        db_session: DBAsyncSession,
        identifier: str = "default",
        team_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """删除成员"""
        url = f"{self.BASE_URL}/accounts/{account_id}/users/{user_id}"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "chatgpt-account-id": account_id
        }
        result = await self._make_request("DELETE", url, headers, db_session=db_session, identifier=identifier, team_id=team_id)
        return result

    async def toggle_beta_feature(
        self,
        access_token: str,
        account_id: str,
        feature: str,
        value: bool,
        db_session: DBAsyncSession,
        identifier: str = "default",
        team_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """开启或关闭 Beta 功能"""
        url = f"{self.BASE_URL}/accounts/{account_id}/beta_features"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {access_token}",
            "chatgpt-account-id": account_id,
            "oai-language": "zh-CN",
        }
        json_data = {"feature": feature, "value": value}
        return await self._make_request("POST", url, headers, json_data, db_session, identifier, team_id=team_id)

    async def get_account_info(
        self,
        access_token: str,
        db_session: DBAsyncSession,
        identifier: str = "default",
        team_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """获取账户和订阅信息"""
        url = f"{self.BASE_URL}/accounts/check/v4-2023-04-27"
        headers = {"Authorization": f"Bearer {access_token}"}
        result = await self._make_request("GET", url, headers, db_session=db_session, identifier=identifier, team_id=team_id)
        if not result["success"]:
            return {
                **result,
                "success": False,
                "accounts": [],
                "error": result["error"],
                "error_code": result.get("error_code"),
                "status_code": result.get("status_code"),
            }
        
        data = result["data"]
        if not isinstance(data, dict) or not isinstance(data.get("accounts"), dict):
            return {"success": False, "accounts": [], "temporary": True,
                    "error": "账户列表响应格式无效", "error_code": "upstream_invalid_response"}
        accounts_data = data.get("accounts", {})
        team_accounts = []
        for aid, info in accounts_data.items():
            if not isinstance(info, dict) or not isinstance(info.get("account"), dict) or not isinstance(info.get("entitlement", {}), dict):
                return {"success": False, "accounts": [], "temporary": True,
                        "error": "账户详情响应格式无效", "error_code": "upstream_invalid_response"}
            account = info.get("account", {})
            entitlement = info.get("entitlement", {})
            if account.get("plan_type") == "team":
                team_accounts.append({
                    "account_id": aid,
                    "name": account.get("name", ""),
                    "plan_type": "team",
                    "account_user_role": account.get("account_user_role", ""),
                    "subscription_plan": entitlement.get("subscription_plan", ""),
                    "expires_at": entitlement.get("expires_at", ""),
                    "has_active_subscription": entitlement.get("has_active_subscription", False)
                })
        return {"success": True, "accounts": team_accounts, "error": None}

    async def get_account_settings(
        self,
        access_token: str,
        account_id: str,
        db_session: DBAsyncSession,
        identifier: str = "default",
        team_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """获取账户设置信息 (包含 beta_settings)"""
        url = f"{self.BASE_URL}/accounts/{account_id}/settings"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "chatgpt-account-id": account_id
        }
        return await self._make_request("GET", url, headers, db_session=db_session, identifier=identifier, team_id=team_id)

    async def refresh_access_token_with_session_token(
        self,
        session_token: str,
        db_session: DBAsyncSession,
        account_id: Optional[str] = None,
        identifier: str = "default",
        team_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """使用 session_token 刷新 AT (使用标识符隔离会话)"""
        url = "https://chatgpt.com/api/auth/session"
        if account_id:
            url += f"?exchange_workspace_token=true&workspace_id={account_id}&reason=setCurrentAccount"
            
        headers = {
            "Accept": "application/json",
            "Cookie": f"__Secure-next-auth.session-token={session_token}"
        }
        
        # 未识别邮箱时使用完整摘要隔离，避免把凭据片段放入会话键。
        if identifier == "default":
            identifier = f"st_{hashlib.sha256(session_token.encode()).hexdigest()}"

        result = await self._make_request(
            "GET", url, headers, db_session=db_session, identifier=identifier,
            team_id=team_id, retry=False,
        )
        if not result["success"]:
            return result
        data = result.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("accessToken"), str) or not data["accessToken"]:
            self._request_guard.defer(identifier, 60, status_code=503, reason="会话响应格式异常")
            return {"success": False, "temporary": True, "error_code": "upstream_invalid_response",
                    "error": "会话响应未包含有效 accessToken"}
        return {"success": True, "access_token": data["accessToken"],
                "session_token": data.get("sessionToken"),
                "id_token": data.get("idToken") or data.get("id_token")}

    async def refresh_access_token_with_refresh_token(
        self,
        refresh_token: str,
        client_id: str,
        db_session: DBAsyncSession,
        identifier: str = "default",
        team_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """合并同账号同凭据的并发刷新，短暂保留轮换结果供等待者落库。"""
        if identifier == "default":
            identifier = f"rt_{hashlib.sha256(refresh_token.encode()).hexdigest()}"
        identity = identity_digest(identifier)
        key = hashlib.sha256(f"{client_id}\0{refresh_token}".encode()).hexdigest()
        async with self._refresh_guard.serialize(identity):
            now = time.monotonic()
            self._refresh_results = {key: entry for key, entry in self._refresh_results.items() if entry[0] > now}
            cached = self._refresh_results.get(key)
            if cached and cached[1] == identity:
                return deepcopy(cached[2])
            result = await self._refresh_access_token_once(
                refresh_token, client_id, db_session, identifier=identifier, team_id=team_id,
            )
            if result.get("success"):
                # OAuth 可以只返回新 AT；此时本次输入 RT 仍是当前凭据。
                result = {**result, "refresh_token": result.get("refresh_token") or refresh_token}
                # 后续轮换后，旧凭据的短期缓存也指向最新结果，防止迟到的
                # 并发调用把已轮换的 RT 覆盖回数据库。不在锁内开启新 DB 事务。
                for prior_key, entry in list(self._refresh_results.items()):
                    if entry[1] == identity and entry[3] == client_id and entry[2].get("refresh_token") == refresh_token:
                        self._refresh_results[prior_key] = (entry[0], identity, deepcopy(result), client_id)
                self._refresh_results[key] = (time.monotonic() + 60, identity, deepcopy(result), client_id)
            return result

    async def _refresh_access_token_once(
        self, refresh_token: str, client_id: str, db_session: DBAsyncSession,
        identifier: str, team_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """使用 refresh_token 刷新 AT（兼容多端点/多请求格式）。"""
        if identifier == "default":
            identifier = f"rt_{hashlib.sha256(refresh_token.encode()).hexdigest()}"

        # 方案 1：当前主流程（JSON + auth.openai.com）
        primary_url = "https://auth.openai.com/oauth/token"
        primary_payload = {
            "client_id": client_id,
            "grant_type": "refresh_token",
            "redirect_uri": "com.openai.sora://auth.openai.com/android/com.openai.sora/callback",
            "refresh_token": refresh_token
        }
        primary_headers = {"Content-Type": "application/json"}

        result = await self._make_request(
            "POST", primary_url, primary_headers, primary_payload, db_session, identifier,
            team_id=team_id, retry=False,
        )
        if result["success"]:
            return self._token_result(result, identifier)

        # 只在明确拒绝请求格式/端点时兼容旧端点。超时、限流和服务端错误
        # 不能重复提交可能已轮换的 refresh_token。
        if result.get("temporary") or result.get("status_code") not in (400, 404, 415):
            return result
        if result.get("error_code") in {"invalid_grant", "token_invalidated", "account_deactivated", "account_suspended", "account_not_found", "user_not_found", "deactivated_workspace"}:
            return result
        if result.get("status_code") == 400 and result.get("error_code") not in {
            "unsupported", "unsupported_grant_type", "unsupported_media_type", "unsupported_endpoint",
        }:
            return result

        # 方案 2：回退到 auth0.openai.com + x-www-form-urlencoded
        # 某些 OAuth 客户端（尤其是 app_xxx）在该端点成功率更高。
        fallback_url = "https://auth0.openai.com/oauth/token"
        fallback_form = {
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": refresh_token,
            "scope": "openid profile email offline_access"
        }
        fallback_headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json"
        }

        fallback = await self._make_request(
            "POST", fallback_url, fallback_headers, db_session=db_session,
            identifier=identifier, team_id=team_id, retry=False, form_data=fallback_form,
        )
        if not fallback["success"]:
            return fallback
        return self._token_result(fallback, identifier)

    def _token_result(self, result: Dict[str, Any], identifier: str) -> Dict[str, Any]:
        data = result.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("access_token"), str) or not data["access_token"]:
            self._request_guard.defer(identifier, 60, status_code=503, reason="Token 响应格式异常")
            return {"success": False, "temporary": True, "error_code": "upstream_invalid_response",
                    "error": "Token 响应未包含有效 access_token"}
        return {"success": True, "access_token": data["access_token"],
                "id_token": data.get("id_token"), "refresh_token": data.get("refresh_token"),
                "data": data}

    def create_oauth_authorize_url(
        self,
        client_id: str,
        redirect_uri: str,
        scope: str = "openid email profile offline_access",
        audience: Optional[str] = None,
        codex_cli_simplified_flow: bool = True,
        id_token_add_organizations: bool = True,
    ) -> Dict[str, str]:
        """生成 OpenAI OAuth 授权链接（PKCE）。"""
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode("utf-8")).digest()
        ).decode("utf-8").rstrip("=")
        state = secrets.token_urlsafe(24)

        query_dict = {
            "client_id": client_id,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "prompt": "login",
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": scope,
            "state": state,
            "codex_cli_simplified_flow": str(codex_cli_simplified_flow).lower(),
            "id_token_add_organizations": str(id_token_add_organizations).lower(),
        }
        if audience:
            query_dict["audience"] = audience

        query = urlencode(query_dict)
        return {
            "authorize_url": f"https://auth.openai.com/oauth/authorize?{query}",
            "code_verifier": verifier,
            "state": state,
        }

    async def exchange_oauth_code(
        self,
        code: str,
        client_id: str,
        redirect_uri: str,
        code_verifier: str,
        db_session: DBAsyncSession,
        identifier: str = "oauth_exchange"
    ) -> Dict[str, Any]:
        """用 OAuth code 兑换 access_token / refresh_token。"""
        url = "https://auth.openai.com/oauth/token"
        payload = {
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        }
        headers = {"Content-Type": "application/json"}

        result = await self._make_request("POST", url, headers, payload, db_session, identifier, retry=False)
        if not result["success"]:
            return {
                **result,
                "success": False,
                "error": f"code 换 token 失败: {result.get('error', '未知错误')}"
            }

        return self._token_result(result, identifier)

    async def clear_session(self, identifier: Optional[str] = None, team_id: Optional[int] = None):
        """清理指定身份的会话，若不提供则清理所有"""
        if identifier:
            key = self._session_key(identifier, team_id)
            if key in self._sessions:
                session = self._sessions.pop(key)
                self._session_profiles.pop(key, None)
                self._session_proxy_signatures.pop(key, None)
                await self._retire_session(session)
        else:
            await self.close()

    async def close(self):
        """关闭所有会话"""
        sessions = list(self._sessions.values())
        self._sessions.clear()
        self._session_profiles.clear()
        self._session_proxy_signatures.clear()
        self._refresh_results.clear()
        for session in sessions:
            await self._retire_session(session)

    async def _retire_session(self, session: AsyncSession):
        if self._session_users.get(id(session), 0):
            self._retired_sessions[id(session)] = session
        else:
            await self._close_session(session)

    @staticmethod
    async def _close_session(session: AsyncSession):
        try:
            await session.close()
        except Exception:
            logger.warning("关闭远端会话失败")


# 创建全局实例
chatgpt_service = ChatGPTService()
