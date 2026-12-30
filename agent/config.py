"""配置读取：环境变量优先，其次 .env 文件；密钥不落代码。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .presets import DEFAULT_TONE_ID, TONE_PRESETS

ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path | None = None) -> None:
    """极简 .env 解析，仅填充尚未设置的环境变量。"""
    target = path or (ROOT / ".env")
    if not target.is_file():
        return
    for raw in target.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    api_key: str
    base_url: str
    model: str
    thinking: bool
    reasoning_effort: str
    timeout: float
    weather_timeout: float
    host: str
    port: int
    # DeepSeek 官方单价（人民币 / 百万 token），按 deepseek-flash 峰谷定价默认值；
    # 可通过 .env 覆盖以适配模型变更或账号协议价。
    price_hit_offpeak: float
    price_miss_offpeak: float
    price_out_offpeak: float
    price_hit_peak: float
    price_miss_peak: float
    price_out_peak: float
    # 多轮会话存储（内存会话，按轮裁剪以控制上下文长度与费用）
    session_ttl_minutes: int
    max_sessions: int
    max_history_turns: int
    max_history_chars: int
    session_trim_enabled: bool
    # L1 会话持久化：默认关闭以保持内存会话行为，enabled 时以 SQLite 镜像落盘
    session_persistence: bool
    session_db_path: str
    # 角色语气预设（配置层）：默认不注入 system，保持向后兼容
    default_tone_id: str
    # L2 跨会话事实记忆：默认关闭；开启后与 SESSION_PERSISTENCE 独立工作
    memory_enabled: bool
    memory_top_k: int
    memory_max_chars: int
    memory_max_items: int
    memory_extract_timeout: float

    @property
    def endpoint(self) -> str:
        return self.base_url.rstrip("/") + "/chat/completions"


def get_settings() -> Settings:
    load_dotenv()
    thinking = os.environ.get("DEEPSEEK_THINKING", "disabled").strip().lower()
    return Settings(
        api_key=os.environ.get("DEEPSEEK_API_KEY", "").strip(),
        base_url=os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip(),
        model=os.environ.get("DEEPSEEK_MODEL", "deepseek-flash").strip(),
        thinking=thinking in ("1", "true", "yes", "enabled", "on"),
        reasoning_effort=os.environ.get("DEEPSEEK_REASONING_EFFORT", "low").strip(),
        timeout=_float("DEEPSEEK_TIMEOUT", 120.0),
        weather_timeout=_float("WEATHER_TIMEOUT", 10.0),
        host=os.environ.get("HOST", "127.0.0.1").strip(),
        port=_int("PORT", 8000),
        price_hit_offpeak=_float("DEEPSEEK_PRICE_HIT_OFFPEAK", 0.02),
        price_miss_offpeak=_float("DEEPSEEK_PRICE_MISS_OFFPEAK", 1.0),
        price_out_offpeak=_float("DEEPSEEK_PRICE_OUT_OFFPEAK", 4.0),
        price_hit_peak=_float("DEEPSEEK_PRICE_HIT_PEAK", 0.04),
        price_miss_peak=_float("DEEPSEEK_PRICE_MISS_PEAK", 2.0),
        price_out_peak=_float("DEEPSEEK_PRICE_OUT_PEAK", 8.0),
        session_ttl_minutes=max(1, _int("SESSION_TTL_MINUTES", 30)),
        max_sessions=max(1, _int("MAX_SESSIONS", 100)),
        max_history_turns=max(1, _int("MAX_HISTORY_TURNS", 10)),
        max_history_chars=max(1000, _int("MAX_HISTORY_CHARS", 48000)),
        session_trim_enabled=os.environ.get("SESSION_TRIM_ENABLED", "disabled").strip().lower()
        in ("1", "true", "yes", "enabled", "on"),
        session_persistence=os.environ.get("SESSION_PERSISTENCE", "disabled").strip().lower()
        in ("1", "true", "yes", "enabled", "on"),
        session_db_path=os.environ.get("SESSION_DB_PATH", ".data/sessions.db").strip()
        or ".data/sessions.db",
        default_tone_id=(
            tone_id if (tone_id := os.environ.get("DEFAULT_TONE_ID", DEFAULT_TONE_ID).strip()) in TONE_PRESETS
            else DEFAULT_TONE_ID
        ),
        memory_enabled=os.environ.get("MEMORY_ENABLED", "disabled").strip().lower()
        in ("1", "true", "yes", "enabled", "on"),
        memory_top_k=min(20, max(1, _int("MEMORY_TOP_K", 5))),
        memory_max_chars=max(200, _int("MEMORY_MAX_CHARS", 2000)),
        memory_max_items=max(20, _int("MEMORY_MAX_ITEMS", 500)),
        memory_extract_timeout=_float("MEMORY_EXTRACT_TIMEOUT", 30.0),
    )
