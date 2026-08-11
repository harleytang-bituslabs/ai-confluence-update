"""App Home 设置页的 Block Kit 渲染（纯函数，不依赖 Slack 连接）。

排版约定：每个设置的标题与说明放在同一个 section 内（行距紧凑），
设置之间用零宽字符空白块拉开间距。Slack mrkdwn 的 *加粗* 在闭合星号
紧跟全角标点时不渲染，加粗段后面始终跟空格或换行。
"""
from __future__ import annotations

from datetime import datetime

import config
from digest import UNIT_DAYS, UNIT_LABEL

# (数字, 单位) 组合下拉；用户存量自定义值会自动插入
INTERVAL_CHOICES = [
    (1, "day"), (2, "day"), (3, "day"), (5, "day"),
    (1, "week"), (2, "week"),
    (1, "month"), (2, "month"), (3, "month"),
]
PAGE_SIZE_CHOICES = [5, 10, 15, 20, 30, 40, 50]

_SPACER = {"type": "section", "text": {"type": "mrkdwn", "text": "​"}}


def render_home(s: dict, notice: str | None = None) -> list[dict]:
    digest_on = s["digest_enabled"]
    ai_on = s["ai_enabled"]
    if digest_on and s["next_run_at"]:
        next_run = datetime.fromisoformat(s["next_run_at"]).astimezone(config.APP_TZ)
        digest_caption = f"推送到本 App 的 Messages · ⏰ 下次 {next_run:%Y-%m-%d %H:%M}"
    else:
        digest_caption = "开启后按推送周期发到本 App 的 Messages"

    blocks: list[dict] = [
        {"type": "header",
         "text": {"type": "plain_text", "text": "Confluence 更新播报", "emoji": True}},
        {"type": "context",
         "elements": [{"type": "mrkdwn", "text": "追踪全站文档更新 · 洛杉矶时间"}]},
    ]
    if notice:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": notice}]})

    blocks += [
        {"type": "divider"},

        # 定时播报
        {"type": "section",
         "text": {"type": "mrkdwn",
                  "text": f"{'🔔' if digest_on else '🔕'} *定时播报* · {'已开启' if digest_on else '未开启'}\n{digest_caption}"},
         "accessory": {"type": "button", "action_id": "toggle_digest",
                       "text": {"type": "plain_text", "text": "关闭" if digest_on else "开启"},
                       "style": "danger" if digest_on else "primary"}},
        _SPACER,

        # AI 简报
        {"type": "section",
         "text": {"type": "mrkdwn",
                  "text": f"{'✨' if ai_on else '💤'} *AI 简报* · {'已开启' if ai_on else '未开启'}\n用 Claude 生成中文摘要"},
         "accessory": {"type": "button", "action_id": "toggle_ai",
                       "text": {"type": "plain_text", "text": "关闭" if ai_on else "开启"},
                       "style": "danger" if ai_on else "primary"}},
        _SPACER,

        # 推送周期：合并下拉直接跟在标题行右侧（accessory 一行只能挂一个控件）
        {"type": "section",
         "text": {"type": "mrkdwn",
                  "text": "⏱️ *推送周期*\n内容覆盖上一个周期内的全部更新"},
         "accessory": {"type": "static_select", "action_id": "set_interval",
                       "initial_option": _interval_option(s["interval_n"], s["interval_unit"]),
                       "options": [_interval_option(n, u)
                                   for n, u in _interval_choices(s["interval_n"], s["interval_unit"])]}},
        _SPACER,

        # 每页篇数
        {"type": "section",
         "text": {"type": "mrkdwn",
                  "text": "📚 *每页篇数*\n单条消息最多列出的文档数，超出可点按钮继续展开"},
         "accessory": {"type": "static_select", "action_id": "set_page_size",
                       "initial_option": _page_option(s["page_size"]),
                       "options": [_page_option(v)
                                   for v in sorted(set(PAGE_SIZE_CHOICES) | {s["page_size"]})]}},

        {"type": "divider"},
        {"type": "actions", "elements": [
            {"type": "button", "action_id": "send_now",
             "text": {"type": "plain_text", "text": "📬 立即发送一次", "emoji": True}},
        ]},
        {"type": "context",
         "elements": [{"type": "mrkdwn",
                       "text": "💡 `/broadcast [数字] day|week|month` 查询更新，如 `/broadcast 3 day` · "
                               "`/export <页面链接>` 导出文档为 Markdown"}]},
    ]
    return blocks


def _interval_choices(cur_n: int, cur_unit: str) -> list[tuple[int, str]]:
    choices = set(INTERVAL_CHOICES) | {(cur_n, cur_unit)}
    return sorted(choices, key=lambda c: (c[0] * UNIT_DAYS[c[1]], UNIT_DAYS[c[1]]))


def _interval_option(n: int, unit: str) -> dict:
    return {"text": {"type": "plain_text", "text": f"每 {n} {UNIT_LABEL[unit]}"},
            "value": f"{n}:{unit}"}


def _page_option(v: int) -> dict:
    return {"text": {"type": "plain_text", "text": f"{v} 篇"}, "value": str(v)}
