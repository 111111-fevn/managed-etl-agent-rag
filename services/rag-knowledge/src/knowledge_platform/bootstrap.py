from uuid import uuid4

from .auth import password_hasher
from .config import Settings
from .db import connect

# Management capabilities are explicit operations, never a content ACL bypass.
ADMIN_PERMISSIONS = [
    "knowledge:read", "knowledge:create", "knowledge:update", "knowledge:delete",
    "knowledge:import", "knowledge:acl", "knowledge:assign",
    "faq:read", "faq:create", "faq:update", "faq:delete", "faq:mine",
    "faq:publish", "faq:reject", "faq:cache", "faq:acl",
    "gap:read", "gap:update", "gap:create",
    "analytics:read", "audit:read", "audit:assign",
    "department:read", "department:create", "department:update", "department:delete",
    "user:read", "user:create", "user:update", "user:delete", "user:assign",
    "role:read", "role:create", "role:update", "role:delete",
    "settings:read", "settings:update", "settings:test", "chat:use",
]


def bootstrap_admin(settings: Settings, username: str, password: str, display_name: str) -> bool:
    """Create initial credentials once; repeating never changes an existing account."""
    if not username.strip() or len(username) > 100 or len(password) < 12 or len(password) > 1024:
        raise ValueError("账号应为1至100字符，初始密码应为12至1024字符")
    with connect(settings) as connection:
        connection.execute("SELECT pg_advisory_xact_lock(721391047)")
        if connection.execute("SELECT id FROM users WHERE username=%s", (username,)).fetchone():
            return False
        role = connection.execute("SELECT id FROM roles WHERE name=%s", ("平台管理员",)).fetchone()
        if role is None:
            role_id = str(uuid4())
            connection.execute(
                "INSERT INTO roles(id,name,permissions) VALUES (%s,%s,%s)",
                (role_id, "平台管理员", ADMIN_PERMISSIONS),
            )
        else:
            role_id = role["id"]
        user_id = str(uuid4())
        connection.execute(
            "INSERT INTO users(id,username,display_name,password_hash) VALUES (%s,%s,%s,%s)",
            (user_id, username, display_name, password_hasher.hash(password)),
        )
        connection.execute("INSERT INTO user_roles(user_id,role_id) VALUES (%s,%s)", (user_id, role_id))
    return True
