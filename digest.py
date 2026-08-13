"""汇总构建：取更新 → 按 space 分组 → Claude 中文摘要 → Slack Block Kit 消息。"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

import config
from confluence_client import PageUpdate, fetch_updates

UNIT_DAYS = {"day": 1, "week": 7, "month": 30}
UNIT_LABEL = {"day": "天", "week": "周", "month": "月"}
_UNIT_ALIASES = {
    "day": "day", "d": "day", "天": "day", "日": "day",
    "week": "week", "w": "week", "周": "week", "週": "week",
    "month": "month", "m": "month", "月": "month",
}


def parse_period(text: str) -> tuple[int, str]:
    """解析 "day" / "3 week" / "2周" 之类的周期表达 → (n, unit)。"""
    text = (text or "").strip().lower() or "day"
    m = re.fullmatch(r"(\d*)\s*([a-z一-鿿]+)", text)
    if not m or m.group(2) not in _UNIT_ALIASES:
        raise ValueError(f"无法识别的周期: {text}")
    n = int(m.group(1) or 1)
    if not 1 <= n <= 365:
        raise ValueError("周期数字须在 1~365 之间")
    return n, _UNIT_ALIASES[m.group(2)]


def period_delta(n: int, unit: str) -> timedelta:
    return timedelta(days=n * UNIT_DAYS[unit])


def period_label(n: int, unit: str) -> str:
    return f"近 {n} {UNIT_LABEL[unit]}"

MAX_BLOCKS = 45            # Slack 单条消息上限 50 block，留余量
SUMMARY_MAX_PAGES = 30     # 送入 Claude 的最多页面数（按时间取最新）
DEFAULT_PAGE_SIZE = 15     # 每页篇数（可在 App Home 按用户设置）


@dataclass
class Digest:
    period_label: str
    since: datetime
    updates: list[PageUpdate]
    summary: str | None
    blocks: list[dict]
    text_fallback: str


def build_digest(n: int = 1, unit: str = "day", *, with_summary: bool = True,
                 page_size: int = DEFAULT_PAGE_SIZE) -> Digest:
    if unit not in UNIT_DAYS:
        raise ValueError(f"未知周期单位: {unit}（可选 day/week/month）")
    label = period_label(n, unit)
    now = datetime.now(config.APP_TZ)
    since = now - period_delta(n, unit)

    updates = fetch_updates(since, with_body=with_summary)
    summary = _ai_summary(updates, label) if with_summary and updates else None
    blocks = _build_blocks(label, since, now, updates, summary, page_size)
    fallback = f"Confluence {label}更新：{len(updates)} 篇文档"
    return Digest(label, since, updates, summary, blocks, fallback)


# ---------- AI 摘要 ----------

def _ai_summary(updates: list[PageUpdate], period_label: str) -> str | None:
    if not config.ANTHROPIC_API_KEY:
        return None
    try:
        import anthropic

        lines = []
        for u in updates[:SUMMARY_MAX_PAGES]:
            line = (
                f"- [{u.space_name}] {u.title}（{u.updated_by} 更新至 v{u.version}"
                f"{'，备注：' + u.version_message if u.version_message else ''}）"
            )
            if u.excerpt:
                line += f"\n  内容摘录：{u.excerpt[:600]}"
            lines.append(line)
        omitted = len(updates) - min(len(updates), SUMMARY_MAX_PAGES)
        doc_list = "\n".join(lines) + (f"\n（另有 {omitted} 篇未列出）" if omitted > 0 else "")

        client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)
        resp = client.messages.create(
            model=config.CLAUDE_MODEL,
            # Opus 5 起思考默认开启，max_tokens 是「思考 + 正文」的总上限，需留足余量
            max_tokens=3000,
            # 摘要不是吃智力的任务，低 effort 省时省钱（默认是 high）
            output_config={"effort": "low"},
            system=(
                "你是团队的文档更新播报助手。根据 Confluence 更新列表写一段简明中文摘要：\n"
                "1. 先用一句话概括本周期整体动态；\n"
                "2. 然后列出 3-5 条最值得关注的重大更新（新文档、大改版、关键决策类内容优先），"
                "每条一行，格式「• 要点 —— 文档名」；\n"
                "3. 只输出摘要正文，不要标题、不要客套话。总长不超过 250 字。"
            ),
            messages=[{"role": "user", "content": f"{period_label}的 Confluence 更新：\n\n{doc_list}"}],
        )
        # 开思考时 content[0] 是 thinking 块（无 .text），必须按类型挑出正文块
        text = next((b.text for b in resp.content if b.type == "text"), "").strip()
        if not text:
            print("[warn] AI 摘要返回空正文，降级为纯列表")
            return None
        return text
    except Exception as e:  # AI 失败不阻塞核心功能，降级为纯列表
        print(f"[warn] AI 摘要失败，降级为纯列表: {e}")
        return None


# ---------- Slack Block Kit ----------

def _dedupe_latest(updates: list[PageUpdate]) -> list[PageUpdate]:
    """同一页面多次更新只保留最新一条（输入已按时间倒序）。"""
    seen: set[str] = set()
    out = []
    for u in updates:
        if u.page_id not in seen:
            seen.add(u.page_id)
            out.append(u)
    return out


def _build_blocks(
    label: str,
    since: datetime,
    now: datetime,
    updates: list[PageUpdate],
    summary: str | None,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> list[dict]:
    header = {
        "type": "header",
        "text": {"type": "plain_text", "text": f"📄 Confluence {label}更新", "emoji": True},
    }
    range_line = {
        "type": "context",
        "elements": [{
            "type": "mrkdwn",
            "text": f"{since:%Y-%m-%d %H:%M} ~ {now:%Y-%m-%d %H:%M}（{config.APP_TZ}）",
        }],
    }
    if not updates:
        return [header, range_line,
                {"type": "section", "text": {"type": "mrkdwn", "text": "这个时间段内没有文档更新 🎉"}}]

    blocks: list[dict] = [header, range_line]
    if summary:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*🤖 AI 摘要*\n{summary}"}})
        blocks.append({"type": "divider"})

    flat = flatten_updates(updates)

    total_note = ""
    if updates and updates[0].truncated_total:
        total_note = f"（更新过多，仅统计最近 {len(updates)} 条）"
    blocks.append({
        "type": "section",
        "text": {"type": "mrkdwn",
                 "text": f"共 *{len(flat)}* 篇文档、*{len(updates)}* 次更新{total_note}"},
    })

    visible = flat[:page_size]
    blocks += list_sections(visible)
    remaining = len(flat) - len(visible)
    if remaining > 0:
        blocks.append(more_button(since, label, offset=len(visible),
                                  page=page_size, remaining=remaining))
    return blocks


def flatten_updates(updates: list[PageUpdate]) -> list[PageUpdate]:
    """去重后按 space 分组展平成确定顺序的列表（分页的统一依据）。"""
    return [u for g in _group_by_space(_dedupe_latest(updates)) for u in g]


def list_sections(items: list[PageUpdate]) -> list[dict]:
    """把（已按 space 相邻排列的）条目渲染成分组 section，超长自动拆块。"""
    sections: list[dict] = []
    i = 0
    while i < len(items):
        key, name = items[i].space_key, items[i].space_name
        group = []
        while i < len(items) and items[i].space_key == key:
            group.append(items[i])
            i += 1
        lines: list[str] = []
        used, first = 0, True
        for u in group:
            line = _format_line(u)
            if used + len(line) > 2700 and lines:  # Slack 单个 section 上限 3000 字符
                sections.append(_space_section(name, lines, first))
                lines, used, first = [], 0, False
            lines.append(line)
            used += len(line) + 1
        if lines:
            sections.append(_space_section(name, lines, first))
    return sections


def _space_section(name: str, lines: list[str], first: bool) -> dict:
    heading = f"*{_escape(name)}*" if first else f"_{_escape(name)}（续）_"
    return {"type": "section", "text": {"type": "mrkdwn", "text": heading + "\n" + "\n".join(lines)}}


def more_button(since: datetime | str, label: str, *, offset: int, page: int, remaining: int) -> dict:
    since_iso = since if isinstance(since, str) else since.isoformat()
    return {"type": "actions", "elements": [{
        "type": "button", "action_id": "show_more",
        "text": {"type": "plain_text",
                 "text": f"⏬ 继续展示 {min(page, remaining)} 篇（还剩 {remaining} 篇）", "emoji": True},
        "value": json.dumps({"since": since_iso, "label": label, "offset": offset, "page": page},
                            separators=(",", ":")),
    }]}


def _group_by_space(deduped: list[PageUpdate]) -> list[list[PageUpdate]]:
    """按 space 分组并按组大小降序排列（顺序确定，供展开按钮复现分组）。"""
    by_space: dict[str, list[PageUpdate]] = defaultdict(list)
    for u in deduped:
        by_space[u.space_key].append(u)
    return sorted(by_space.values(), key=len, reverse=True)


def hidden_updates(updates: list[PageUpdate], shown_map: dict[str, int]) -> list[PageUpdate]:
    """根据摘要消息里记录的各 space 已显示条数，还原被隐藏的条目。"""
    hidden: list[PageUpdate] = []
    for items in _group_by_space(_dedupe_latest(updates)):
        space_key = items[0].space_key
        if space_key in shown_map:
            hidden.extend(items[shown_map[space_key]:])
    return hidden


def _format_line(u: PageUpdate) -> str:
    icon = "📝" if u.content_type == "page" else "📰"
    return f"{icon} <{u.url}|{_escape(u.title)}> · {u.updated_by} · {u.updated_at:%m-%d %H:%M}"


def build_full_list_messages(label: str, updates: list[PageUpdate],
                             *, title: str | None = None) -> list[list[dict]]:
    """不截断的列表（默认标题为完整列表），按 Slack 限制切成多条消息的 blocks。"""
    deduped = _dedupe_latest(updates)
    title = title or f"📄 *Confluence {label}更新 · 完整列表* （共 {len(deduped)} 篇）"
    messages: list[list[dict]] = []
    cur: list[dict] = [{"type": "section", "text": {"type": "mrkdwn", "text": title}}]
    for items in _group_by_space(deduped):
        space_name = items[0].space_name
        heading = f"*{_escape(space_name)}* （{len(items)} 篇）"
        lines, used = [], 0
        chunks: list[str] = []
        for u in items:
            line = _format_line(u)
            if used + len(line) > 2700:
                chunks.append("\n".join(lines))
                lines, used = [], 0
            lines.append(line)
            used += len(line) + 1
        if lines:
            chunks.append("\n".join(lines))
        for i, chunk in enumerate(chunks):
            if len(cur) >= MAX_BLOCKS:
                messages.append(cur)
                cur = []
            prefix = heading if i == 0 else f"_{_escape(space_name)}（续）_"
            cur.append({"type": "section", "text": {"type": "mrkdwn", "text": f"{prefix}\n{chunk}"}})
    if cur:
        messages.append(cur)
    return messages


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_text(digest: Digest) -> str:
    """终端预览用的纯文本渲染。"""
    out = [f"=== Confluence {digest.period_label}更新（{len(digest.updates)} 次更新）==="]
    if digest.summary:
        out += ["", "[AI 摘要]", digest.summary]
    by_space: dict[str, list[PageUpdate]] = defaultdict(list)
    for u in _dedupe_latest(digest.updates):
        by_space[u.space_name].append(u)
    for space_name, items in sorted(by_space.items(), key=lambda kv: -len(kv[1])):
        out += ["", f"## {space_name}（{len(items)} 篇）"]
        for u in items:
            out.append(f"  - {u.title} · {u.updated_by} · {u.updated_at:%m-%d %H:%M}")
            out.append(f"    {u.url}")
    return "\n".join(out)
