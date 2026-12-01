"""Small, dependency-free validation helpers for security-sensitive inputs."""


# These are placeholders commonly copied from examples or left over from first
# deployments.  They are rejected even if they happen to meet the length rule.
_EXAMPLE_PASSWORDS = {
    "admin123",
    "password",
    "password123",
    "admin-password",
    "adminpassword",
    "default-password",
    "example-password",
    "123456",
    "12345678",
    "changeme",
    "change-me",
    "your-password",
    "your-password-here",
}


def validate_new_password(password: str) -> None:
    """Validate a new administrator password without ever logging it.

    The upper character limit prevents unexpectedly large configuration input;
    bcrypt's byte-length compatibility handling remains the responsibility of
    ``AuthService`` when the validated password is hashed.
    """
    if not isinstance(password, str):
        raise ValueError("管理员密码必须是文本")
    if not 12 <= len(password) <= 1024:
        raise ValueError("管理员密码长度须为 12 至 1024 个字符")
    if not password.strip() or len(set(password)) == 1:
        raise ValueError("管理员密码不能仅包含空白或单一重复字符")
    if password.strip().casefold() in _EXAMPLE_PASSWORDS:
        raise ValueError("管理员密码不能使用示例默认值")
