"""A2A 对外入口的开关、钥匙和身份校验。

- 开关存在 AppSetting（键值配置表），改了立即生效，不用重启。
- 钥匙只存 SHA-256 哈希；明文只在创建时返回一次。
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import A2AKey, AppSetting, User

KEY_ENABLED = "a2a_enabled"
KEY_PUBLIC_URL = "a2a_public_url"          # 对外地址（可选，反向代理后面时填）
KEY_ALLOW_PRIVATE_URLS = "a2a_allow_private_urls"   # 允许对方给内网文件链接
KEY_SHOW_THOUGHT = "a2a_show_thought"      # 把思考过程也推给调用方（调试用）

DEFAULTS: Dict[str, str] = {
    KEY_ENABLED: "0",
    KEY_PUBLIC_URL: "",
    KEY_ALLOW_PRIVATE_URLS: "0",
    KEY_SHOW_THOUGHT: "0",
}

KEY_PREFIX = "a2a_"


async def get_settings(session: AsyncSession) -> Dict[str, Any]:
    rows = (await session.execute(select(AppSetting).where(AppSetting.key.in_(list(DEFAULTS))))).scalars().all()
    raw = dict(DEFAULTS)
    raw.update({r.key: r.value for r in rows})
    return {
        "enabled": raw[KEY_ENABLED] == "1",
        "public_url": raw[KEY_PUBLIC_URL].strip().rstrip("/"),
        "allow_private_urls": raw[KEY_ALLOW_PRIVATE_URLS] == "1",
        "show_thought": raw[KEY_SHOW_THOUGHT] == "1",
    }


async def set_settings(session: AsyncSession, vals: Dict[str, Any]) -> Dict[str, Any]:
    mapping = {"enabled": KEY_ENABLED, "public_url": KEY_PUBLIC_URL,
               "allow_private_urls": KEY_ALLOW_PRIVATE_URLS, "show_thought": KEY_SHOW_THOUGHT}
    for k, v in vals.items():
        key = mapping.get(k)
        if key is None or v is None:
            continue
        value = ("1" if v else "0") if isinstance(v, bool) else str(v).strip()
        row = await session.get(AppSetting, key)
        if row is None:
            session.add(AppSetting(key=key, value=value))
        else:
            row.value = value
    await session.commit()
    return await get_settings(session)


def hash_key(plain: str) -> str:
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()


async def create_key(session: AsyncSession, *, name: str, user_id: int, created_by: Optional[int]) -> Tuple[A2AKey, str]:
    plain = KEY_PREFIX + secrets.token_urlsafe(32)
    row = A2AKey(name=name.strip() or "未命名", prefix=plain[:10], key_hash=hash_key(plain),
                 user_id=user_id, created_by=created_by)
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row, plain


def extract_key(headers: Any) -> str:
    auth = headers.get("authorization", "") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (headers.get("x-api-key", "") or "").strip()


async def authenticate(session: AsyncSession, plain: str) -> Optional[Tuple[A2AKey, User]]:
    if not plain:
        return None
    row = (await session.execute(select(A2AKey).where(A2AKey.key_hash == hash_key(plain)))).scalar_one_or_none()
    if row is None or row.revoked_at is not None:
        return None
    user = await session.get(User, row.user_id)
    if user is None:
        return None
    now = datetime.now(timezone.utc)
    last = row.last_used_at
    if last is not None and last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    if last is None or now - last > timedelta(seconds=60):     # 不必每次请求都写库
        row.last_used_at = now
        await session.commit()
    return row, user


def base_url_for(request: Any, public_url: str) -> str:
    """对外地址：管理员填了就用它；否则按请求推断（尊重反向代理头）。"""
    if public_url:
        return public_url.rstrip("/")
    h = request.headers
    proto = (h.get("x-forwarded-proto") or request.url.scheme or "http").split(",")[0].strip()
    host = (h.get("x-forwarded-host") or h.get("host") or request.url.netloc).split(",")[0].strip()
    return f"{proto}://{host}"
