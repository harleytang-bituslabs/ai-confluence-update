"""手动推送 CLI：python post_digest.py [N] day|week|month [--dry-run] [--no-ai] [--channel ...]

日常定时播报由 bot.py 内置调度器负责（在 Slack App Home 里配置）；
本脚本用于终端预览（--dry-run）或手动往频道推一份汇总。
"""
from __future__ import annotations

import argparse

import config
from digest import build_digest, parse_period, render_text


def main() -> None:
    parser = argparse.ArgumentParser(description="推送 Confluence 更新汇总到 Slack 频道")
    parser.add_argument("period", nargs="+",
                        help='统计周期，如 "day"、"week"、"3 day"、"2 week"')
    parser.add_argument("--dry-run", action="store_true", help="只在终端打印，不发 Slack")
    parser.add_argument("--no-ai", action="store_true", help="跳过 AI 摘要")
    parser.add_argument("--channel", default=None, help="覆盖 SLACK_DIGEST_CHANNEL")
    args = parser.parse_args()

    n, unit = parse_period(" ".join(args.period))
    digest = build_digest(n, unit, with_summary=not args.no_ai)

    if args.dry_run:
        print(render_text(digest))
        return

    channel = args.channel or config.SLACK_DIGEST_CHANNEL
    if not channel:
        raise SystemExit("缺少环境变量: SLACK_DIGEST_CHANNEL（或用 --channel 指定）")
    config.require_slack()

    from slack_sdk import WebClient

    client = WebClient(token=config.SLACK_BOT_TOKEN)
    client.chat_postMessage(channel=channel, blocks=digest.blocks, text=digest.text_fallback)
    print(f"已推送 {digest.period_label}更新（{len(digest.updates)} 次更新）到 {channel}")


if __name__ == "__main__":
    main()
