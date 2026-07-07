# ai-confluence-update

追踪 Confluence 全站文档更新并接入 Slack：

- **按需查询**：在任意频道或 App 的 Messages 里输入 `/confluence [数字] day|week|month`（如 `/confluence week`、`/confluence 3 day`），机器人返回该周期内更新的文档链接（按 space 分组）
- **App Home 设置页**：点击 App → **Home** 界面，可开关定时播报、开关 AI 简报、设置推送周期（数字 + 天/周/月），并可"立即发送一次"
- **定时播报**：按 Home 里设置的周期，自动把汇总发到 App 的 **Messages** 界面（机器人私信），每人独立配置
- **AI 简报**：开启后用 Claude 生成中文摘要（重大更新亮点 + 一句话总结），失败自动降级为纯列表
- 所有时间均为**洛杉矶时间**（America/Los_Angeles，自动处理夏令时）
- 走 Slack **Socket Mode**（出站 WebSocket），服务器**不需要开放任何入站端口**

## 架构

```
bot.py            常驻进程（systemd user 服务）：
                    /confluence 斜杠命令 + App Home 设置页 + 内置定时调度器
digest.py         核心：取数 → 按 space 分组 → Claude 摘要 → Block Kit 消息
confluence_client.py  Confluence Cloud CQL 搜索 + 分页 + 链接构建
settings_store.py 每个用户的 Home 设置持久化（settings.json）
post_digest.py    手动 CLI：终端预览（--dry-run）或手动往频道推一份汇总
config.py         加载 .env
```

## 安装

```bash
cd /home/ubuntu/harley/projects/ai-confluence-update
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env   # 填入各项凭证（已有 .env 则跳过）
chmod 600 .env         # 共用机器，务必收紧权限
```

## 创建 Slack App（一次性，手动操作）

1. 打开 https://api.slack.com/apps → **Create New App** → From scratch，名字如 `Confluence 更新播报`，选公司 workspace
2. 左栏 **Socket Mode** → 打开开关 → 按提示生成 App-Level Token（scope 选 `connections:write`）→ 得到 `xapp-...`，填入 `.env` 的 `SLACK_APP_TOKEN`
3. 左栏 **OAuth & Permissions** → Bot Token Scopes 添加：`chat:write`、`commands`、`im:write`
4. 左栏 **App Home**：
   - 勾选 **Home Tab**（设置页）
   - 勾选 **Messages Tab**（接收推送；"Allow users to send Slash commands and messages from the messages tab" 也建议勾上，方便直接在 Messages 里用 `/confluence`）
5. 左栏 **Event Subscriptions** → Enable Events → **Subscribe to bot events** 添加 `app_home_opened`（Socket Mode 下无需填 Request URL）
6. 左栏 **Slash Commands** → Create New Command：
   - Command: `/confluence`
   - Short description: `查询 Confluence 文档更新`
   - Usage hint: `[数字] day|week|month`
7. 左栏 **Install App** → Install to Workspace（改过 scopes/events 后需 Reinstall）→ 得到 `xoxb-...`，填入 `.env` 的 `SLACK_BOT_TOKEN`

## 使用

**Slack 里**：

- `/confluence` — 近 1 天更新；`/confluence week` — 近 1 周；`/confluence 3 day` — 近 3 天
- 点击 App → **Home**：开关定时播报 / AI 简报，设置周期（数字填 1~365，按回车保存；单位选 天/周/月），推送会出现在 **Messages** 界面
- 周期含义：每 N 天/周/月推送一次，内容覆盖上一个周期内的全部更新（月按 30 天计）

**终端里**（调试 / 手动推频道用）：

```bash
# 终端预览（不发 Slack，不需要 Slack token）
.venv/bin/python post_digest.py week --dry-run
.venv/bin/python post_digest.py 3 day --dry-run --no-ai

# 手动推一份到频道（需 SLACK_DIGEST_CHANNEL 或 --channel，机器人须已在频道内）
.venv/bin/python post_digest.py day --channel C0123456789
```

## 部署（systemd user 服务，不需要 root）

定时播报由 bot 进程内置调度器执行（每 30 秒检查一次各用户的下次推送时间），**无需 cron**；只要 bot 服务在跑，Home 里的设置就会生效。

```bash
mkdir -p ~/.config/systemd/user
cp deploy/confluence-bot.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now confluence-bot
loginctl enable-linger ubuntu   # 让服务在 ssh 退出后继续运行（可能需要 sudo）

# 常用命令
systemctl --user status confluence-bot
systemctl --user restart confluence-bot
journalctl --user -u confluence-bot -f    # 看日志
```

## 排障

| 现象 | 检查 |
|------|------|
| `/confluence` 无响应 | `systemctl --user status confluence-bot`；bot 是否在跑、SLACK_APP_TOKEN 是否有效 |
| Home 界面空白 | Event Subscriptions 里是否加了 `app_home_opened`；App Home 里 Home Tab 是否勾选；改完需 Reinstall App |
| 定时播报没收到 | Home 里定时播报是否开启、下次推送时间是否已到；`journalctl --user -u confluence-bot` 看调度日志；bot 服务停机期间错过的周期会在恢复后补发一次 |
| 推送报 `missing_scope` | Bot Token Scopes 缺 `im:write`，加上后 Reinstall App 并更新 `.env` 的 token |
| Confluence 401/403 | `.env` 里 Atlassian token 是否过期；token 属主账号的 space 权限决定能看到哪些文档 |
| 没有 AI 摘要只有列表 | Home 里 AI 简报是否开启；ANTHROPIC_API_KEY 缺失或调用失败（属降级行为，看日志里的 `[warn]`） |

## 说明

- 追踪范围是 API token 属主账号**可见的全部 space**（page + blogpost）
- 同一文档一个周期内多次更新，列表里只显示最新一次
- 每个用户的设置存在 `settings.json`，重启服务不丢失
- 官方替代品 "Confluence Cloud for Slack" 只能逐条实时推送、不支持按周期聚合，故自建
