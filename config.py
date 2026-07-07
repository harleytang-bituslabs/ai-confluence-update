"""集中加载 .env 配置，兼容 CONFLUENCE_* 回退命名。"""
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

PROJECT_DIR = Path(__file__).resolve().parent
load_dotenv(PROJECT_DIR / ".env")


def _get(*names: str, required: bool = True, default: str | None = None) -> str | None:
    for name in names:
        value = os.environ.get(name)
        if value:
            return value.strip()
    if default is not None:
        return default
    if required:
        raise SystemExit(f"缺少环境变量: {' 或 '.join(names)}（请检查 .env）")
    return None


# Atlassian / Confluence（兼容旧项目的 CONFLUENCE_* 命名）
ATLASSIAN_BASE_URL = _get("ATLASSIAN_BASE_URL", "CONFLUENCE_BASE_URL").rstrip("/")
ATLASSIAN_EMAIL = _get("ATLASSIAN_EMAIL", "CONFLUENCE_EMAIL")
ATLASSIAN_API_TOKEN = _get("ATLASSIAN_API_TOKEN", "CONFLUENCE_API_TOKEN")

# Anthropic（缺失时 digest 自动降级为纯列表）
ANTHROPIC_API_KEY = _get("ANTHROPIC_API_KEY", required=False)
CLAUDE_MODEL = _get("AJT_MODEL", required=False, default="claude-opus-4-8")

# Slack（bot.py / post_digest.py 用；--dry-run 预览不需要）
SLACK_BOT_TOKEN = _get("SLACK_BOT_TOKEN", required=False)
SLACK_APP_TOKEN = _get("SLACK_APP_TOKEN", required=False)
SLACK_DIGEST_CHANNEL = _get("SLACK_DIGEST_CHANNEL", required=False)

APP_TZ = ZoneInfo(_get("APP_TZ", required=False, default="America/Los_Angeles"))


def require_slack(*, need_app_token: bool = False) -> None:
    missing = []
    if not SLACK_BOT_TOKEN:
        missing.append("SLACK_BOT_TOKEN")
    if need_app_token and not SLACK_APP_TOKEN:
        missing.append("SLACK_APP_TOKEN")
    if missing:
        raise SystemExit(
            f"缺少环境变量: {', '.join(missing)}（Slack App 创建步骤见 README.md）"
        )
