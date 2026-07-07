"""Confluence Cloud 客户端：按时间窗口拉取全站页面/博客更新（CQL 搜索 + 分页）。"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import requests

import config

SEARCH_PATH = "/wiki/rest/api/content/search"
PAGE_LIMIT = 50
MAX_RESULTS = 1000  # 单次查询兜底上限，防止极端情况下无限翻页

_session = requests.Session()
_session.auth = (config.ATLASSIAN_EMAIL, config.ATLASSIAN_API_TOKEN)
_session.headers["Accept"] = "application/json"


@dataclass
class PageUpdate:
    page_id: str
    title: str
    url: str
    space_key: str
    space_name: str
    content_type: str  # page | blogpost
    updated_by: str
    updated_at: datetime
    version: int
    version_message: str = ""
    excerpt: str = ""
    truncated_total: int | None = field(default=None)  # 结果被截断时记录总数


def _strip_html(storage_html: str, limit: int = 1500) -> str:
    text = re.sub(r"<[^>]+>", " ", storage_html)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def fetch_updates(since: datetime, *, with_body: bool = False) -> list[PageUpdate]:
    """拉取 since 之后有更新的 page/blogpost，按更新时间倒序。

    with_body=True 时额外带回正文摘录（供 AI 摘要用，响应体更大）。
    """
    # CQL 的裸时间戳按 Confluence 站点用户时区解释（未必是 APP_TZ），
    # 这里加 26h 缓冲覆盖所有时区偏差，取回后再按精确时间过滤。
    buffered = since - timedelta(hours=26)
    ts = buffered.astimezone(config.APP_TZ).strftime("%Y-%m-%d %H:%M")
    cql = f'lastModified >= "{ts}" and type in (page, blogpost) order by lastmodified desc'
    expand = "version,space,history"
    if with_body:
        expand += ",body.storage"

    updates: list[PageUpdate] = []
    truncated = False
    url = config.ATLASSIAN_BASE_URL + SEARCH_PATH
    params: dict | None = {"cql": cql, "limit": PAGE_LIMIT, "expand": expand}

    while url:
        resp = _session.get(url, params=params, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        page_items = [_parse_result(item) for item in data.get("results", [])]
        updates.extend(u for u in page_items if u.updated_at >= since)
        # 结果按更新时间倒序：本页末尾已早于 since 就不用再翻页了
        if page_items and page_items[-1].updated_at < since:
            break
        if len(updates) >= MAX_RESULTS:
            truncated = True
            break
        # _links.next 是相对 /wiki 上下文的路径（见响应里的 _links.base）
        next_link = data.get("_links", {}).get("next")
        url = config.ATLASSIAN_BASE_URL + "/wiki" + next_link if next_link else None
        params = None  # next 链接已带全部参数

    if truncated:
        for u in updates:
            u.truncated_total = MAX_RESULTS
    return updates


def _parse_result(item: dict) -> PageUpdate:
    version = item.get("version", {})
    space = item.get("space", {})
    by = version.get("by", {}) or {}
    webui = item.get("_links", {}).get("webui", "")
    when = version.get("when", "")
    updated_at = (
        datetime.fromisoformat(when.replace("Z", "+00:00")).astimezone(config.APP_TZ)
        if when
        else datetime.now(config.APP_TZ)
    )
    body_html = (item.get("body", {}).get("storage", {}) or {}).get("value", "")
    return PageUpdate(
        page_id=item.get("id", ""),
        title=item.get("title", "(无标题)"),
        url=config.ATLASSIAN_BASE_URL + "/wiki" + webui,
        space_key=space.get("key", "?"),
        space_name=space.get("name", space.get("key", "?")),
        content_type=item.get("type", "page"),
        updated_by=by.get("displayName", "未知"),
        updated_at=updated_at,
        version=version.get("number", 1),
        version_message=version.get("message", "") or "",
        excerpt=_strip_html(body_html) if body_html else "",
    )


if __name__ == "__main__":
    # 冒烟测试：拉取近 7 天更新
    from datetime import timedelta

    since = datetime.now(config.APP_TZ) - timedelta(days=7)
    results = fetch_updates(since)
    print(f"近 7 天共 {len(results)} 条更新")
    for u in results[:10]:
        print(f"  [{u.space_key}] {u.title} — {u.updated_by} @ {u.updated_at:%m-%d %H:%M} v{u.version}")
        print(f"    {u.url}")
