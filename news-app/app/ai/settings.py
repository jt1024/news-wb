"""AI 运行期配置：后台填写的键值覆盖 .env 静态值，改完立即生效。

背景：解读 worker 是独立进程，改 .env 需要重启才生效；MiniMax 余额耗尽时
临时换 key/模型必须能在线切换。本模块把配置放进 ai_settings 表，后台
POST /api/admin/ai-settings 写入后，下次 chat() 调用即读到新值。

优先级：数据库非空值 > .env 静态值 > 内置默认值。
空字符串表示「未覆盖」，会回退到 .env；要清空某项须显式调用 clear_setting。
"""
from __future__ import annotations

from sqlalchemy import select

from .. import config
from ..db import SessionLocal, engine
from ..models import AiSetting


def _ensure_table() -> None:
    """独立脚本/测试进程不经过 FastAPI startup，这里兜底建表。"""
    try:
        AiSetting.__table__.create(bind=engine, checkfirst=True)
    except Exception:
        pass  # 只读场景或库不可用时静默，调用方会回退 .env


_ensure_table()

# 允许后台填写的配置键与默认值来源
# 结构：key -> (env 静态值, 内置默认)
DEFAULTS: dict[str, tuple[str, str]] = {
    "AI_PROVIDER": (config.AI_PROVIDER, ""),
    "AI_API_KEY": (config.AI_API_KEY, ""),
    "AI_BASE_URL": ("", ""),  # 自定义 endpoint，留空则用 provider 内置映射
    "AI_MODEL": (config.AI_MODEL, ""),
    "AI_MODEL_STRONG": (config.AI_MODEL_STRONG, ""),
    "AI_FALLBACK_PROVIDER": (config.AI_FALLBACK_PROVIDER, ""),
    "AI_FALLBACK_API_KEY": (config.AI_FALLBACK_API_KEY, ""),
    "AI_FALLBACK_BASE_URL": ("", ""),
    "AI_FALLBACK_MODEL": (config.AI_FALLBACK_MODEL, ""),
}

SECRET_KEYS = {"AI_API_KEY", "AI_FALLBACK_API_KEY"}
EDITABLE_KEYS = set(DEFAULTS)


def _row_value(key: str) -> str | None:
    """读单个覆盖值；返回 None 表示未覆盖（DB 无此键或读库失败）。"""
    try:
        with SessionLocal() as db:
            row = db.execute(
                select(AiSetting).where(AiSetting.key == key)
            ).scalar_one_or_none()
        return row.value.strip() if row else None
    except Exception:
        # 表尚未迁移、或测试临时库场景：静默回退静态配置
        return None


def get_setting(key: str) -> str:
    """返回生效值：DB 覆盖优先，其次 .env 静态值，最后内置默认。"""
    if key not in DEFAULTS:
        raise KeyError(f"未知的 AI 配置项: {key}")
    env_val, builtin = DEFAULTS[key]
    db_val = _row_value(key)
    if db_val:
        return db_val
    return env_val or builtin


def get_all() -> dict[str, str]:
    return {key: get_setting(key) for key in DEFAULTS}


def mask(value: str) -> str:
    """API key 脱敏：只保留头 6 尾 4，其余打码；空值原样返回。"""
    if not value:
        return ""
    if len(value) <= 10:
        return value[:2] + "*" * (len(value) - 2)
    return value[:6] + "*" * (len(value) - 10) + value[-4:]


def public_config() -> dict[str, str]:
    """给后台展示：key 脱敏，其余明文。"""
    out = {}
    for key, value in get_all().items():
        out[key] = mask(value) if key in SECRET_KEYS else value
    return out


def save_settings(values: dict[str, str]) -> list[str]:
    """写入覆盖值。返回实际写入的键列表。

    只接受 EDITABLE_KEYS 内的键；空字符串跳过（不覆盖，保留 .env 值）。
    """
    from datetime import datetime

    written = []
    with SessionLocal() as db:
        for key, raw in values.items():
            if key not in EDITABLE_KEYS:
                continue
            value = str(raw).strip()
            if not value:
                continue
            row = db.execute(
                select(AiSetting).where(AiSetting.key == key)
            ).scalar_one_or_none()
            if row is None:
                db.add(AiSetting(key=key, value=value, updated_at=datetime.now()))
            else:
                row.value = value
                row.updated_at = datetime.now()
            written.append(key)
        db.commit()
    return written


def clear_settings(keys: list[str]) -> list[str]:
    """删除覆盖值，使其回退 .env。返回实际删除的键。"""
    removed = []
    with SessionLocal() as db:
        for key in keys:
            if key not in EDITABLE_KEYS:
                continue
            row = db.execute(
                select(AiSetting).where(AiSetting.key == key)
            ).scalar_one_or_none()
            if row:
                db.delete(row)
                removed.append(key)
        db.commit()
    return removed


# ---- 供 client / pipeline 使用的语义化取值 ----
def enabled() -> bool:
    return bool(get_setting("AI_PROVIDER") and get_setting("AI_API_KEY"))


def base_url() -> str:
    custom = get_setting("AI_BASE_URL")
    if custom:
        return custom
    return config.AI_BASE_URLS.get(get_setting("AI_PROVIDER"), "")


def model() -> str:
    m = get_setting("AI_MODEL")
    return m or config.AI_DEFAULT_MODELS.get(get_setting("AI_PROVIDER"), "")


def strong_model() -> str:
    return get_setting("AI_MODEL_STRONG") or model()


def fallback_enabled() -> bool:
    return bool(
        get_setting("AI_FALLBACK_PROVIDER")
        and get_setting("AI_FALLBACK_API_KEY")
        and fallback_base_url()
    )


def fallback_base_url() -> str:
    custom = get_setting("AI_FALLBACK_BASE_URL")
    if custom:
        return custom
    return config.AI_BASE_URLS.get(get_setting("AI_FALLBACK_PROVIDER"), "")


def fallback_model() -> str:
    m = get_setting("AI_FALLBACK_MODEL")
    return m or config.AI_DEFAULT_MODELS.get(get_setting("AI_FALLBACK_PROVIDER"), "")


def provider() -> str:
    return get_setting("AI_PROVIDER")


def fallback_provider() -> str:
    return get_setting("AI_FALLBACK_PROVIDER")
