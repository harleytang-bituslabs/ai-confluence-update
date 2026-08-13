# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Setup
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env && chmod 600 .env      # shared machine — tighten permissions

# Terminal preview of a digest (no Slack tokens needed, but Atlassian creds are)
.venv/bin/python post_digest.py week --dry-run
.venv/bin/python post_digest.py 3 day --dry-run --no-ai

# Module smoke tests (each has a __main__)
.venv/bin/python confluence_client.py                       # fetch last 7 days
.venv/bin/python confluence_export.py '<confluence page url>'   # export to /tmp, print head of MD

# Run the bot locally (Socket Mode — no inbound port needed)
.venv/bin/python bot.py

# Deployed as a systemd *user* service (no root)
systemctl --user restart confluence-bot
journalctl --user -u confluence-bot -f
```

There is no test suite. Verification is `--dry-run`, the per-module `__main__`
smoke tests, and reading `journalctl` after a restart.

## Architecture

A Slack bot that tracks site-wide Confluence updates. One long-lived process
(`bot.py`) does everything: slash commands, App Home settings UI, and an
in-process scheduler. No cron, no web server.

```
bot.py               Socket Mode process: /broadcast, /export, App Home actions, scheduler thread
digest.py            fetch → dedupe → group by space → Claude summary → Block Kit
confluence_client.py CQL search over page+blogpost, pagination, PageUpdate dataclass, shared _session
confluence_export.py page → Markdown: v2 API view HTML → soup preprocess → markdownify → zip w/ images
home_view.py         pure Block Kit rendering of the App Home settings page
settings_store.py    per-Slack-user settings in settings.json (gitignored, atomic tmp+replace writes)
post_digest.py       CLI: --dry-run preview or manual push to a channel
config.py            .env loading; import-time SystemExit if Atlassian vars are missing
```

Data flows one way: `confluence_client` knows nothing about Slack,
`digest` knows nothing about the bot, `bot.py` wires them together.

### Things that will bite you

**Slack's 3-second ack.** Every command handler must `ack()` immediately and do
the real work in a `threading.Thread(daemon=True)`, then `respond(...)`. Fetch +
Claude summary routinely takes longer than 3s. Follow the existing pattern in
`handle_broadcast` / `handle_export`.

**Pagination depends on deterministic ordering.** The "继续展示" button carries
only `{since, label, offset, page}` in its `value` — clicking it re-runs
`fetch_updates(since)` and re-slices. `flatten_updates()` (dedupe-latest →
group by space → sort groups by size desc) must stay a pure, stable function of
the fetch result, or page 2 will overlap or skip page 1. Same for
`hidden_updates()`.

**Block Kit limits are hard-coded margins**, not guesses: 45 blocks/message
(cap is 50), 2700 chars/section (cap is 3000), 5 messages per `response_url`.
`list_sections()` and `build_full_list_messages()` split on these.

**CQL timestamps are interpreted in the Confluence *site* timezone**, not
`APP_TZ`. `fetch_updates` deliberately over-fetches with a 26h buffer and then
filters precisely in Python. Don't "optimize" the buffer away.

**Image export needs the attachment API.** Requesting an `<img src>`
`/wiki/download/...` URL directly returns 401 — `_download_images` matches by
filename against `_attachment_download_links()` from the v1 attachment API.
`confluence_export` reuses `confluence_client._session` for its auth.

**Backwards-compat handlers exist on purpose.** `set_interval_n`,
`set_interval_unit`, `set_unit_*`, and `show_full_list` serve buttons in
messages/Home views published by older versions. Don't delete them when
changing the current UI; add alongside.

**AI summary is a soft dependency.** Missing `ANTHROPIC_API_KEY` or any
exception in `_ai_summary` degrades to a plain list with a `[warn]` log. Keep
that property — never let a Claude failure break a digest.

**Scheduler catch-up semantics.** If the service was down across several
periods, `_scheduler_loop` advances `next_run_at` past `now` in a loop so only
*one* make-up digest is sent, not N.

## Conventions

- User-facing Slack strings, docstrings, and inline comments in this repo are
  **Chinese**; identifiers and log format strings are English. Match the
  surrounding file. (This overrides the English-comments rule in `~/harley/CLAUDE.md`
  for this project — the deployed audience is Chinese-speaking.)
- **Commit messages are English**, per `~/harley/CLAUDE.md`. The two oldest
  commits are Chinese and without a conventional-commit prefix — don't follow
  that precedent.
- All timestamps go through `config.APP_TZ` (America/Los_Angeles, DST-aware).
  Never use naive `datetime.now()`.
- `config._get` accepts fallback env names (`CONFLUENCE_*` aliases for
  `ATLASSIAN_*`); `CLAUDE_MODEL` reads `AJT_MODEL`, inherited from the
  ai-jira-ticket project it shares credentials with.
- Never commit `.env` or `settings.json` (both gitignored).
