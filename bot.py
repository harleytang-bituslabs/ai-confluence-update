"""Slack 常驻机器人（Socket Mode）：
- /broadcast [N] day|week|month 按需查询更新汇总
- /export <Confluence 页面链接> 导出文档为 Markdown（有图打包 zip）
- App Home 设置页：定时播报开关、AI 简报开关、自定义周期（数字 + 天/周/月）
- 进程内调度器按每个用户的设置定时把汇总私信到其 Messages 界面
"""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk.errors import SlackApiError

import json

import config
import settings_store
from confluence_client import fetch_updates
from confluence_export import ExportError, export_page, parse_confluence_urls
from digest import (build_digest, build_full_list_messages, flatten_updates,
                    hidden_updates, list_sections, more_button, parse_period,
                    period_delta, period_label)
from home_view import render_home

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("confluence-bot")

config.require_slack(need_app_token=True)
app = App(token=config.SLACK_BOT_TOKEN)

USAGE = "用法 `/broadcast [数字] day|week|month` ，如 `/broadcast week` 或 `/broadcast 3 day` （默认 day）"
EXPORT_USAGE = "用法 `/export <Confluence 页面链接>` ，可一次贴多个链接"
SCHEDULER_TICK_SECONDS = 30


# ---------- 斜杠命令 ----------

@app.command("/broadcast")
def handle_broadcast(ack, command, respond):
    text = (command.get("text") or "").strip()
    if text.lower() in ("help", "-h", "--help"):
        ack(USAGE)
        return
    try:
        n, unit = parse_period(text)
    except ValueError as e:
        ack(f"{e}。{USAGE}")
        return

    label = period_label(n, unit)
    s = settings_store.get_user(command["user_id"])
    # Slack 要求 3 秒内 ack；查询 + AI 摘要耗时较长，转后台线程完成后再 respond
    ack(f"正在汇总{label}的 Confluence 更新，请稍候…")

    def work():
        try:
            digest = build_digest(n, unit, with_summary=s["ai_enabled"],
                                  page_size=s["page_size"])
            respond(blocks=digest.blocks, text=digest.text_fallback, response_type="in_channel")
        except Exception:
            logger.exception("查询失败")
            respond("查询失败，请稍后重试或查看服务日志（journalctl --user -u confluence-bot）")

    threading.Thread(target=work, daemon=True).start()


@app.command("/export")
def handle_export(ack, command, respond, client):
    pages = parse_confluence_urls(command.get("text") or "")
    if not pages:
        ack(EXPORT_USAGE)
        return
    ack(f"正在导出 {len(pages)} 篇文档，请稍候…（含图片的文档会打包成 zip）")
    channel_id = command["channel_id"]

    def work():
        for page_id, url in pages:
            try:
                result = export_page(page_id)
                try:
                    n_img = len(result.image_paths)
                    comment = (f"📄 *{result.title}*\n"
                               + (f"含 {n_img} 张图片，已打包为 zip（`{result.md_path.name}` + `images/`，"
                                  f"MD 内以相对路径引用图片）"
                                  if n_img else "无图片，纯 Markdown 文档"))
                    client.files_upload_v2(channel=channel_id,
                                           file=str(result.file_to_send),
                                           filename=result.file_to_send.name,
                                           title=result.title,
                                           initial_comment=comment)
                finally:
                    result.cleanup()
            except ExportError as e:
                respond(f"⚠️ 导出失败：{e}\n{url}", response_type="ephemeral", replace_original=False)
            except SlackApiError as e:
                err = e.response.get("error", "")
                logger.exception("上传失败 (%s)", err)
                if err in ("not_in_channel", "channel_not_found"):
                    respond("⚠️ 机器人不在这个频道，无法上传文件：先 `/invite` 机器人进来，"
                            "或到本 App 的 Messages 界面使用 `/export`",
                            response_type="ephemeral", replace_original=False)
                elif err == "missing_scope":
                    respond("⚠️ 缺少 `files:write` 权限：请在 Slack 后台 OAuth & Permissions 添加后 Reinstall App",
                            response_type="ephemeral", replace_original=False)
                else:
                    respond(f"⚠️ 上传失败（{err}），请稍后重试", response_type="ephemeral", replace_original=False)
            except Exception:
                logger.exception("导出失败")
                respond(f"⚠️ 导出失败，请稍后重试或查看服务日志\n{url}",
                        response_type="ephemeral", replace_original=False)

    threading.Thread(target=work, daemon=True).start()


# ---------- App Home 设置页 ----------

def _publish_home(client, user_id: str, notice: str | None = None) -> None:
    s = settings_store.get_user(user_id)
    client.views_publish(user_id=user_id, view={"type": "home", "blocks": render_home(s, notice)})


def _reschedule(user_id: str, s: dict) -> dict:
    """开启播报或修改周期后，下次推送时间 = 现在 + 周期。"""
    if s["digest_enabled"]:
        next_run = datetime.now(config.APP_TZ) + period_delta(s["interval_n"], s["interval_unit"])
        return settings_store.update_user(user_id, next_run_at=next_run.isoformat())
    return settings_store.update_user(user_id, next_run_at=None)


@app.event("app_home_opened")
def on_home_opened(client, event):
    if event.get("tab") == "home":
        _publish_home(client, event["user"])


@app.action("toggle_digest")
def on_toggle_digest(ack, body, client):
    ack()
    user_id = body["user"]["id"]
    s = settings_store.get_user(user_id)
    s = settings_store.update_user(user_id, digest_enabled=not s["digest_enabled"])
    _reschedule(user_id, s)
    _publish_home(client, user_id)


@app.action("toggle_ai")
def on_toggle_ai(ack, body, client):
    ack()
    user_id = body["user"]["id"]
    s = settings_store.get_user(user_id)
    settings_store.update_user(user_id, ai_enabled=not s["ai_enabled"])
    _publish_home(client, user_id)


@app.action(re.compile(r"^set_unit_(day|week|month)$"))
def on_set_unit(ack, body, action, client):
    ack()
    user_id = body["user"]["id"]
    s = settings_store.update_user(user_id, interval_unit=action["value"])
    _reschedule(user_id, s)
    _publish_home(client, user_id, notice="✅ 推送周期已更新")


# 旧版 Home 页面（未刷新时）的合并式周期下拉兼容
@app.action("set_interval")
def on_set_interval(ack, body, action, client):
    ack()
    user_id = body["user"]["id"]
    n, unit = action["selected_option"]["value"].split(":")
    s = settings_store.update_user(user_id, interval_n=int(n), interval_unit=unit)
    _reschedule(user_id, s)
    _publish_home(client, user_id, notice="✅ 推送周期已更新")


@app.action("set_interval_n")
def on_set_interval_n(ack, body, action, client):
    ack()
    user_id = body["user"]["id"]
    s = settings_store.update_user(user_id, interval_n=int(action["selected_option"]["value"]))
    _reschedule(user_id, s)
    _publish_home(client, user_id, notice="✅ 推送周期已更新")


@app.action("set_interval_unit")
def on_set_interval_unit(ack, body, action, client):
    ack()
    user_id = body["user"]["id"]
    s = settings_store.update_user(user_id, interval_unit=action["selected_option"]["value"])
    _reschedule(user_id, s)
    _publish_home(client, user_id, notice="✅ 推送周期已更新")


@app.action("set_page_size")
def on_set_page_size(ack, body, action, client):
    ack()
    user_id = body["user"]["id"]
    settings_store.update_user(user_id, page_size=int(action["selected_option"]["value"]))
    _publish_home(client, user_id, notice="✅ 每页篇数已更新")


@app.action("send_now")
def on_send_now(ack, body, client):
    ack()
    user_id = body["user"]["id"]

    def work():
        try:
            _send_digest_dm(client, user_id, settings_store.get_user(user_id))
            _publish_home(client, user_id, notice="✅ 已发送，请查看本 App 的 Messages 界面")
        except Exception:
            logger.exception("立即发送失败")
            _publish_home(client, user_id, notice="⚠️ 发送失败，请查看服务日志")

    threading.Thread(target=work, daemon=True).start()
    _publish_home(client, user_id, notice="⏳ 正在生成并发送…")


@app.action("show_more")
def on_show_more(ack, body, action, respond, client):
    ack()
    payload = json.loads(action["value"])
    since = datetime.fromisoformat(payload["since"])
    offset, page = payload["offset"], payload["page"]
    channel = (body.get("channel") or {}).get("id", "")

    def work():
        try:
            flat = flatten_updates(fetch_updates(since))
            batch = flat[offset:offset + page]
            total = len(flat)
            if not batch:
                respond(text="没有更多文档了", response_type="ephemeral", replace_original=False)
                return
            blocks = [{"type": "section",
                       "text": {"type": "mrkdwn",
                                "text": f"⏬ *{payload['label']}更新* · 第 {offset + 1}–{offset + len(batch)} 篇，共 {total} 篇"}}]
            blocks += list_sections(batch)
            shown = offset + len(batch)
            if shown < total:
                blocks.append(more_button(payload["since"], payload["label"],
                                          offset=shown, page=page, remaining=total - shown))
            if channel.startswith("D"):  # 私信里直接发正常消息
                client.chat_postMessage(channel=channel, blocks=blocks, text="更多文档")
            else:  # 频道里发仅自己可见的消息，避免刷屏
                respond(blocks=blocks, text="更多文档",
                        response_type="ephemeral", replace_original=False)
        except Exception:
            logger.exception("继续展示失败")
            respond(text="获取失败，请稍后重试", response_type="ephemeral", replace_original=False)

    threading.Thread(target=work, daemon=True).start()


# 旧版消息上的按钮兼容（完整列表 / 只补发隐藏部分）
@app.action("show_full_list")
def on_show_full_list(ack, body, action, respond, client):
    ack()
    payload = json.loads(action["value"])
    since = datetime.fromisoformat(payload["since"])
    channel = (body.get("channel") or {}).get("id", "")

    def work():
        try:
            updates = fetch_updates(since)
            if "shown" in payload:  # 只补发摘要里被折叠的条目，不重复已显示的
                hidden = hidden_updates(updates, payload["shown"])
                messages = build_full_list_messages(
                    payload["label"], hidden,
                    title=f"📄 *{payload['label']}更新 · 未显示的 {len(hidden)} 篇*")
            else:  # 旧版消息上的按钮：完整列表
                messages = build_full_list_messages(payload["label"], updates)
            for blocks in messages[:5]:  # response_url 最多允许 5 条
                if channel.startswith("D"):  # 私信里直接发正常消息
                    client.chat_postMessage(channel=channel, blocks=blocks, text="完整列表")
                else:  # 频道里发仅自己可见的消息，避免刷屏
                    respond(blocks=blocks, text="完整列表",
                            response_type="ephemeral", replace_original=False)
            if len(messages) > 5:
                respond(text="列表过长，仅显示了前 5 条消息，可用更短的周期查询",
                        response_type="ephemeral", replace_original=False)
        except Exception:
            logger.exception("查看完整列表失败")
            respond(text="获取完整列表失败，请稍后重试",
                    response_type="ephemeral", replace_original=False)

    threading.Thread(target=work, daemon=True).start()


# ---------- 定时推送（进程内调度器，输出到用户 Messages） ----------

def _send_digest_dm(client, user_id: str, s: dict) -> None:
    digest = build_digest(s["interval_n"], s["interval_unit"],
                          with_summary=s["ai_enabled"], page_size=s["page_size"])
    channel = client.conversations_open(users=user_id)["channel"]["id"]
    client.chat_postMessage(channel=channel, blocks=digest.blocks, text=digest.text_fallback)
    logger.info("已推送 %s 更新给 %s（%d 次更新）", digest.period_label, user_id, len(digest.updates))


def _scheduler_loop() -> None:
    while True:
        now = datetime.now(config.APP_TZ)
        for user_id, s in settings_store.all_users().items():
            s = {**settings_store.DEFAULTS, **s}
            if not (s["digest_enabled"] and s["next_run_at"]):
                continue
            next_run = datetime.fromisoformat(s["next_run_at"])
            if next_run > now:
                continue
            try:
                _send_digest_dm(app.client, user_id, s)
            except Exception:
                logger.exception("定时推送给 %s 失败", user_id)
            while next_run <= now:  # 服务停机错过多个周期时只补发一次
                next_run += period_delta(s["interval_n"], s["interval_unit"])
            settings_store.update_user(user_id, next_run_at=next_run.isoformat())
        time.sleep(SCHEDULER_TICK_SECONDS)


if __name__ == "__main__":
    threading.Thread(target=_scheduler_loop, daemon=True, name="scheduler").start()
    logger.info("启动 Socket Mode 连接…（调度器已启动，tick=%ss）", SCHEDULER_TICK_SECONDS)
    SocketModeHandler(app, config.SLACK_APP_TOKEN).start()
