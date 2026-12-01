"""Local-only utility for rotating the administrator password.

The password is read from an interactive terminal and is never accepted as a
command-line argument, printed, or persisted outside the existing database.
"""
import asyncio
import getpass
import sys

from app.database import AsyncSessionLocal
from app.services.auth import auth_service
from app.utils.security import validate_new_password


async def reset_admin_password(new_password: str) -> bool:
    """Store a validated password hash and rotate the admin session version."""
    validate_new_password(new_password)
    password_hash = auth_service.hash_password(new_password)
    async with AsyncSessionLocal() as session:
        return await auth_service.set_admin_password_hash(password_hash, session)


def _read_new_password() -> str:
    password = getpass.getpass("请输入新的管理员密码: ")
    confirmation = getpass.getpass("请再次输入新的管理员密码: ")
    if password != confirmation:
        raise ValueError("两次输入的管理员密码不一致")
    return password


def main() -> int:
    if len(sys.argv) != 1:
        print("不支持通过命令行参数传入管理员密码", file=sys.stderr)
        return 1
    try:
        new_password = _read_new_password()
        validate_new_password(new_password)
        if not asyncio.run(reset_admin_password(new_password)):
            raise RuntimeError("管理员密码重置失败")
    except (ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("已取消管理员密码重置", file=sys.stderr)
        return 1
    except Exception:
        # Do not expose database errors that could contain connection details.
        print("管理员密码重置失败", file=sys.stderr)
        return 1

    print("管理员密码已重置，现有登录会话已失效")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
