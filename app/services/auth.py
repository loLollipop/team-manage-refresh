"""
认证服务
处理管理员登录、密码验证和 Session 管理
"""
import base64
import asyncio
import hashlib
import logging
import secrets
import bcrypt
from typing import Optional, Dict, Any, Tuple
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Setting
from app.config import settings
from app.utils.security import validate_new_password

logger = logging.getLogger(__name__)


class AuthService:
    """认证服务类"""

    def __init__(self):
        """初始化认证服务"""
        pass

    # bcrypt 会静默截断超过 72 字节的密码；为了行为可预测，
    # 在哈希/校验入口用 SHA256 预先压缩成固定长度字节串，再交给 bcrypt。
    # 这里选择 base64 编码而非原始 digest 以确保不含 NUL 字节（bcrypt 会在 NUL 处截断）。
    _BCRYPT_MAX_INPUT_BYTES = 72
    _PASSWORD_HASH_KEY = "admin_password_hash"
    _SESSION_VERSION_KEY = "admin_session_version"

    @staticmethod
    def _new_session_version() -> str:
        """生成与密码材料无关、可安全放入签名 Session 的版本标识。"""
        return secrets.token_urlsafe(32)

    async def _get_auth_snapshot(
        self,
        db_session: AsyncSession,
    ) -> Tuple[Optional[str], Optional[str]]:
        """在一个数据库语句的一致性快照中读取密码哈希和会话版本。"""
        result = await db_session.execute(
            select(Setting.key, Setting.value).where(
                Setting.key.in_((self._PASSWORD_HASH_KEY, self._SESSION_VERSION_KEY))
            )
        )
        values = dict(result.all())
        return (
            values.get(self._PASSWORD_HASH_KEY),
            values.get(self._SESSION_VERSION_KEY),
        )

    @staticmethod
    def _prepare_for_bcrypt(password: str) -> bytes:
        password_bytes = password.encode('utf-8')
        if len(password_bytes) <= AuthService._BCRYPT_MAX_INPUT_BYTES:
            return password_bytes
        digest = hashlib.sha256(password_bytes).digest()
        return base64.b64encode(digest)

    def hash_password(self, password: str) -> str:
        """
        哈希密码

        Args:
            password: 明文密码

        Returns:
            哈希后的密码
        """
        password_bytes = self._prepare_for_bcrypt(password)
        salt = bcrypt.gensalt()
        hashed = bcrypt.hashpw(password_bytes, salt)
        return hashed.decode('utf-8')

    def _verify_password_detailed(self, password: str, hashed_password: str) -> str:
        """
        验证密码并返回具体走通的路径。

        返回值:
            "primary"  —— 使用当前逻辑（含长密码 SHA256 预处理）匹配成功
            "legacy"   —— 旧版本直接交给 bcrypt 由其截断至 72 字节的行为匹配成功
            ""         —— 密码错误或校验异常
        """
        try:
            hashed_bytes = hashed_password.encode('utf-8')
            # 1. 先尝试当前逻辑
            prepared = self._prepare_for_bcrypt(password)
            if bcrypt.checkpw(prepared, hashed_bytes):
                return "primary"

            # 2. 如果密码超过 72 字节，旧版本的 bcrypt(<4.1) 会静默截断到 72 字节，
            #    因此数据库里可能存在基于截断输入生成的哈希；为保证这些老哈希能被
            #    自动识别并升级，这里做一次兼容性兜底。
            #    现代 bcrypt(>=4.1) 会对超长输入直接 raise ValueError，我们手动截断
            #    到 72 字节来复现旧版本的匹配行为。
            password_bytes = password.encode('utf-8')
            if len(password_bytes) > self._BCRYPT_MAX_INPUT_BYTES:
                truncated = password_bytes[:self._BCRYPT_MAX_INPUT_BYTES]
                try:
                    if bcrypt.checkpw(truncated, hashed_bytes):
                        return "legacy"
                except ValueError:
                    pass
            return ""
        except Exception as e:
            logger.error(f"密码验证失败: {e}")
            return ""

    def verify_password(self, password: str, hashed_password: str) -> bool:
        """
        验证密码

        Args:
            password: 明文密码
            hashed_password: 哈希后的密码

        Returns:
            是否匹配
        """
        return bool(self._verify_password_detailed(password, hashed_password))

    async def get_admin_password_hash(self, db_session: AsyncSession) -> Optional[str]:
        """
        从数据库获取管理员密码哈希

        Args:
            db_session: 数据库会话

        Returns:
            密码哈希，如果不存在则返回 None
        """
        try:
            stmt = select(Setting).where(Setting.key == self._PASSWORD_HASH_KEY)
            result = await db_session.execute(stmt)
            setting = result.scalar_one_or_none()

            if setting:
                return setting.value
            return None

        except Exception as e:
            logger.error(f"获取管理员密码哈希失败: {e}")
            return None

    async def get_admin_session_version(self, db_session: AsyncSession) -> Optional[str]:
        """直接从数据库读取当前会话版本；不经过 SettingsService 缓存。"""
        try:
            stmt = select(Setting.value).where(Setting.key == self._SESSION_VERSION_KEY)
            result = await db_session.execute(stmt)
            return result.scalar_one_or_none()
        except Exception as e:
            logger.error(f"获取管理员会话版本失败: {e}")
            return None

    async def is_admin_session_version_current(
        self,
        session_version: str,
        db_session: AsyncSession,
    ) -> bool:
        """校验 Session 版本。任何数据库错误或缺失值都按未认证处理。"""
        if not isinstance(session_version, str) or not session_version:
            return False

        current_version = await self.get_admin_session_version(db_session)
        if not current_version:
            return False
        return secrets.compare_digest(session_version, current_version)

    async def set_admin_password_hash(
        self,
        password_hash: str,
        db_session: AsyncSession
    ) -> bool:
        """
        设置管理员密码哈希到数据库

        Args:
            password_hash: 密码哈希
            db_session: 数据库会话

        Returns:
            是否成功
        """
        try:
            # 直接设置密码属于凭据变更，必须在同一事务中轮换会话版本。
            result = await db_session.execute(
                select(Setting).where(
                    Setting.key.in_((self._PASSWORD_HASH_KEY, self._SESSION_VERSION_KEY))
                )
            )
            settings_by_key = {setting.key: setting for setting in result.scalars()}
            setting = settings_by_key.get(self._PASSWORD_HASH_KEY)

            if setting:
                # 更新
                setting.value = password_hash
            else:
                # 创建
                setting = Setting(
                    key=self._PASSWORD_HASH_KEY,
                    value=password_hash,
                    description="管理员密码哈希"
                )
                db_session.add(setting)

            next_version = self._new_session_version()
            version_setting = settings_by_key.get(self._SESSION_VERSION_KEY)
            if version_setting:
                version_setting.value = next_version
            else:
                db_session.add(Setting(
                    key=self._SESSION_VERSION_KEY,
                    value=next_version,
                    description="管理员会话撤销版本",
                ))

            await db_session.commit()
            logger.info("管理员密码哈希已更新")
            return True

        except Exception as e:
            await db_session.rollback()
            logger.error(f"设置管理员密码哈希失败: {e}")
            return False

    async def initialize_admin_password(self, db_session: AsyncSession) -> bool:
        """
        初始化管理员密码
        如果数据库中没有密码哈希，则从配置文件读取并哈希后存储

        Args:
            db_session: 数据库会话

        Returns:
            是否成功
        """
        try:
            # 密码和会话版本共同构成认证状态。旧数据库可能只有密码哈希，
            # 此时补建版本会自然使所有不含版本的旧 Cookie 失效。
            result = await db_session.execute(
                select(Setting).where(
                    Setting.key.in_((self._PASSWORD_HASH_KEY, self._SESSION_VERSION_KEY))
                ).execution_options(populate_existing=True)
            )
            auth_settings = {row.key: row for row in result.scalars()}
            password_setting = auth_settings.get(self._PASSWORD_HASH_KEY)
            version_setting = auth_settings.get(self._SESSION_VERSION_KEY)
            existing_hash = password_setting.value if password_setting is not None else None
            existing_version = version_setting.value if version_setting is not None else None

            if existing_hash and existing_version:
                logger.info("管理员密码已存在，跳过初始化")
                return True

            # 从配置读取密码
            admin_password = settings.admin_password

            if not existing_hash:
                validate_new_password(admin_password)
                if password_setting is None:
                    password_setting = Setting(key=self._PASSWORD_HASH_KEY, description="管理员密码哈希")
                    db_session.add(password_setting)
                password_setting.value = self.hash_password(admin_password)
            if not existing_version or not existing_hash:
                if version_setting is None:
                    version_setting = Setting(key=self._SESSION_VERSION_KEY, description="管理员会话撤销版本")
                    db_session.add(version_setting)
                version_setting.value = self._new_session_version()

            await db_session.commit()
            logger.info("管理员认证状态初始化成功")
            return True

        except IntegrityError:
            # 多实例可能同时补建缺失记录。唯一键冲突后重新读取共享库，
            # 只要另一实例已经完成初始化即可继续启动。
            await db_session.rollback()
            try:
                password_hash, session_version = await self._get_auth_snapshot(db_session)
                return bool(password_hash and session_version)
            except Exception as e:
                logger.error(f"并发初始化管理员认证状态后读取失败: {e}")
                return False
        except Exception as e:
            await db_session.rollback()
            logger.error(f"初始化管理员密码失败: {e}")
            return False

    async def verify_admin_login(
        self,
        password: str,
        db_session: AsyncSession
    ) -> Dict[str, Any]:
        """
        验证管理员登录

        Args:
            password: 密码
            db_session: 数据库会话

        Returns:
            结果字典，包含 success, message, error
        """
        try:
            # 一个 SELECT 同时读取密码和版本，防止并发改密时把旧密码登录
            # 误签为新的会话版本。
            password_hash, session_version = await self._get_auth_snapshot(db_session)

            if not password_hash or not session_version:
                # 尝试初始化
                initialized = await self.initialize_admin_password(db_session)
                if initialized:
                    password_hash, session_version = await self._get_auth_snapshot(db_session)

                if not password_hash or not session_version:
                    return {
                        "success": False,
                        "message": None,
                        "error": "系统错误：无法获取管理员密码"
                    }

            # 验证密码
            match_path = await asyncio.to_thread(self._verify_password_detailed, password, password_hash)
            if match_path:
                if match_path == "legacy":
                    # 旧版本哈希被本次登录识别出来了，借这次成功登录顺手
                    # 升级到新的 SHA256 预处理哈希；失败也不影响本次登录。
                    try:
                        new_hash = await asyncio.to_thread(self.hash_password, password)
                        upgraded = await db_session.execute(
                            update(Setting)
                            .where(
                                Setting.key == self._PASSWORD_HASH_KEY,
                                Setting.value == password_hash,
                            )
                            .values(value=new_hash)
                            .execution_options(synchronize_session=False)
                        )
                        if upgraded.rowcount == 1:
                            await db_session.commit()
                            logger.info("检测到旧版 bcrypt 哈希，已在本次登录成功后升级为新格式")
                        else:
                            await db_session.rollback()
                    except Exception as e:
                        await db_session.rollback()
                        logger.warning(f"升级管理员密码哈希失败（不影响本次登录）: {e}")
                logger.info("管理员登录成功")
                return {
                    "success": True,
                    "message": "登录成功",
                    "error": None,
                    "session_version": session_version,
                }
            else:
                logger.warning("管理员登录失败：密码错误")
                return {
                    "success": False,
                    "message": None,
                    "error": "密码错误"
                }

        except Exception as e:
            logger.error(f"验证管理员登录失败: {e}")
            return {
                "success": False,
                "message": None,
                "error": f"登录失败: {str(e)}"
            }

    async def change_admin_password(
        self,
        old_password: str,
        new_password: str,
        db_session: AsyncSession
    ) -> Dict[str, Any]:
        """
        修改管理员密码

        Args:
            old_password: 旧密码
            new_password: 新密码
            db_session: 数据库会话

        Returns:
            结果字典，包含 success, message, error
        """
        try:
            # 密码哈希与版本必须来自同一个快照；随后用两个条件更新做
            # 乐观并发控制，避免并发改密覆盖彼此。
            password_hash, session_version = await self._get_auth_snapshot(db_session)
            if (
                not password_hash
                or not session_version
                or not await asyncio.to_thread(self._verify_password_detailed, old_password, password_hash)
            ):
                return {
                    "success": False,
                    "message": None,
                    "error": "旧密码错误"
                }

            # 哈希新密码
            validate_new_password(new_password)
            new_password_hash = await asyncio.to_thread(self.hash_password, new_password)
            next_session_version = self._new_session_version()

            password_update = await db_session.execute(
                update(Setting)
                .where(
                    Setting.key == self._PASSWORD_HASH_KEY,
                    Setting.value == password_hash,
                )
                .values(value=new_password_hash)
                .execution_options(synchronize_session=False)
            )
            version_update = await db_session.execute(
                update(Setting)
                .where(
                    Setting.key == self._SESSION_VERSION_KEY,
                    Setting.value == session_version,
                )
                .values(value=next_session_version)
                .execution_options(synchronize_session=False)
            )
            if password_update.rowcount != 1 or version_update.rowcount != 1:
                await db_session.rollback()
                return {
                    "success": False,
                    "message": None,
                    "error": "认证状态已变化，请重试"
                }

            await db_session.commit()
            logger.info("管理员密码修改成功，所有旧会话已撤销")
            return {
                "success": True,
                "message": "密码修改成功",
                "error": None
            }

        except Exception as e:
            await db_session.rollback()
            logger.error(f"修改管理员密码失败: {e}")
            return {
                "success": False,
                "message": None,
                "error": f"密码修改失败: {str(e)}"
            }


# 创建全局实例
auth_service = AuthService()
