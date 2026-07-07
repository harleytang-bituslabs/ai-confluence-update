"""按 Slack 用户持久化 App Home 设置（settings.json，线程安全）。"""
from __future__ import annotations

import json
import threading

import config

_PATH = config.PROJECT_DIR / "settings.json"
_lock = threading.Lock()

DEFAULTS = {
    "digest_enabled": False,   # 定时播报开关
    "ai_enabled": True,        # AI 简报开关
    "interval_n": 1,           # 周期数字
    "interval_unit": "day",    # day | week | month
    "next_run_at": None,       # ISO 时间串，下次推送时间
    "page_size": 15,           # 每页篇数：单条消息最多列出的文档数
}


def _load() -> dict:
    if not _PATH.exists():
        return {}
    try:
        return json.loads(_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def all_users() -> dict[str, dict]:
    with _lock:
        return _load()


def get_user(user_id: str) -> dict:
    with _lock:
        return {**DEFAULTS, **_load().get(user_id, {})}


def update_user(user_id: str, **changes) -> dict:
    with _lock:
        data = _load()
        user = {**DEFAULTS, **data.get(user_id, {}), **changes}
        data[user_id] = user
        tmp = _PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
        tmp.replace(_PATH)
        return user
