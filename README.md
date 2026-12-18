# wechat-orca-bridge

English | [简体中文](README.zh-CN.md)

> **Disclaimer:** This is an unofficial community project, not affiliated with, endorsed by, or supported by Tencent or WeChat. It is built on the publicly documented Tencent iLink Bot / ClawBot protocol and may stop working if that protocol changes. Use at your own risk, and only with accounts you own or are authorized to use.

`wechat-orca-bridge` connects personal WeChat, WeCom (Enterprise WeChat), and Feishu (Lark) bots to local **Orca** bots and project agents in both directions. Incoming messages, mentions, and attachments are routed to the right local agent session; agents can push progress and final results back to the chat through a CLI or a loopback HTTP API.

All three adapters share the same routing table, inbox directory, deduplication store, and SQLite session map, so you can run one bridge or combine the adapters in a single process.

## Architecture

```mermaid
flowchart LR
    WX["Personal WeChat (iLink Bot API)"] <-->|"getupdates / sendmessage + CDN AES-128-ECB"| BRIDGE["wechat-orca-bridge"]
    WC["WeCom AI bot (long-connection WebSocket)"] <-->|"aibot_msg_callback / aibot_respond_msg / aibot_send_msg"| WECOM["WeCom adapter (wecom-run)"]
    FS["Feishu self-built app bot (long-connection WebSocket)"] <-->|"im.message.receive_v1 / im/v1/messages/:id/reply (thread reply) / resources"| FEISHU["Feishu adapter (feishu-run)"]
    BRIDGE -->|"built-in commands /help /routes /status /new"| WX
    BRIDGE -->|"default / /assistant /personal / @assistant"| GR["Orca Bot: assistant"]
    BRIDGE -->|"/work / @work"| WK["Orca Bot: work"]
    BRIDGE -->|"/strategy / @strategy"| PS["Orca Worktree: strategy"]
    BRIDGE -->|"@<any bot name> (dynamic lookup)"| DYN["Orca Bot: <local bot>"]
    WECOM -->|"bot binding orca_bot / route + sender userid mapping"| GR & WK & PS
    FEISHU -->|"bot binding orca_bot / route + sender open_id mapping"| GR & WK & PS
    GR & WK & PS & DYN -->|"HTTP POST 127.0.0.1:8789/send, /wecom/send, /feishu/send or CLI send"| BRIDGE
```

At a glance:

```
WeChat / WeCom / Feishu
        │  inbound message + attachments
        ▼
  wechat-orca-bridge  ──►  static route / @bot / per-sender binding / default
        │                       │
        │                       ▼
        │                 Orca bot or worktree agent session (persisted per route + user)
        ▼                       │
  inbox/YYYY-MM-DD/             │  CLI `send` or loopback HTTP API
  state.db (SQLite)             ▼
        └──────────────►  reply sent back to the chat
```

Configuration lives in `~/.config/wechat-orca-bridge/config.toml` (override with `WECHAT_ORCA_CONFIG_DIR`). Data lives in `~/.local/share/wechat-orca-bridge/` (override with `WECHAT_ORCA_DATA_DIR`), including decrypted attachments under `inbox/` and `state.db` for cursors, deduplication, `context_token` cache, and `(route, user) -> orca_session_id` mappings.

## Features

- **Personal WeChat adapter (iLink Bot / ClawBot)**: long-poll `getupdates`, QR-code login, text chunks, AES-128-ECB CDN media download/upload (image, file, video, voice), and quote/voice extraction.
- **WeCom AI bot adapter (API mode / long connection)**: subscribes over WebSocket with `BotID + Secret`, streams ACK and final replies, strips group `@` placeholders, decrypts AES-256-CBC media, deduplicates by `msgid`, and rate-limits per conversation.
- **Feishu self-built app bot adapter (long connection)**: receives `im.message.receive_v1` over the official WebSocket endpoint, replies through `POST /open-apis/im/v1/messages/:message_id/reply` so group replies stay in the same thread (`reply_in_thread`), handles `230071` / `230072` fallbacks, downloads message resources, and caches `tenant_access_token`.
- **Unified routing**: static prefixes, `@BotName`, keywords, per-sender `user_routes`, bot `orca_bot` / `route` bindings, and a global default route, with precedence clearly defined.
- **Persistent sessions**: each `(route, user)` pair maps to a reusable Orca session; `/new [route]` clears a cached session. Session keys are namespaced per adapter and bot (`wecom:<bot>:<userid>`, `feishu:<bot>:<open_id>`).
- **Built-in commands**: `/help`, `/routes`, `/status`, and `/new` answer immediately without waking an LLM.
- **Attachments to local files**: inbound images, files, video, and audio are saved under `inbox/YYYY-MM-DD/<msg_id>_<filename>` and included in the agent prompt with their local paths.
- **Proactive push**: any local agent can send text or files back via the CLI or the bearer-token-protected loopback HTTP API.
- **Multi-bot, multi-user**: multiple WeCom or Feishu bots can run concurrently in one process with isolated sessions and per-bot credentials.
- **Secret hygiene**: secrets are resolved from environment variables by preference, redacted in `repr`, logs, and check commands, and never written by the setup flow.

## Install

Requirements:

- Python >= 3.12
- [uv](https://docs.astral.sh/uv/)
- The local `orca` CLI on `PATH` (used to list bots, launch worktree chats, and send/read/wait for turns)
- Optional: macOS `launchd` or Linux `systemd` for background operation

```bash
git clone <your-repo-url> wechat-orca-bridge
cd wechat-orca-bridge
uv sync
```

## Quick start

1. **Create the configuration file** from the annotated example:

   ```bash
   mkdir -p ~/.config/wechat-orca-bridge
   cp config.example.toml ~/.config/wechat-orca-bridge/config.toml
   chmod 600 ~/.config/wechat-orca-bridge/config.toml
   ```

   Edit the routes, `orca_bot` names (for example `assistant`, `work`, or your own local bot names), and bot credentials. Keep the file at mode `0600`.

2. **Optional: log in to personal WeChat** (skip if you only use WeCom or Feishu):

   ```bash
   uv run wechat-orca-bridge login
   # optionally export the QR code:
   uv run wechat-orca-bridge login --qr-out ~/Desktop/ilink-qr.png
   ```

   Login saves `~/.config/wechat-orca-bridge/account.json` with mode `0600`. If `allow_from` is empty, the scanned account's `ilink_user_id` is added automatically; all other senders are rejected by default.

3. **Check configuration and routes**:

   ```bash
   uv run wechat-orca-bridge status --check-orca
   uv run wechat-orca-bridge routes
   uv run wechat-orca-bridge wecom-check --config ~/.config/wechat-orca-bridge/config.toml
   uv run wechat-orca-bridge feishu-check --config ~/.config/wechat-orca-bridge/config.toml
   ```

   The `wecom-check` and `feishu-check` commands are static validators: they do not connect to the real platform.

4. **Run the bridge**:

   ```bash
   # Everything enabled in config.toml (WeChat long-poll + WeCom + Feishu)
   uv run wechat-orca-bridge run

   # Or run an adapter in its own process
   uv run wechat-orca-bridge wecom-run --config ~/.config/wechat-orca-bridge/config.toml
   uv run wechat-orca-bridge feishu-run --config ~/.config/wechat-orca-bridge/config.toml
   ```

   Only one process may bind the configured HTTP API port (`127.0.0.1:8789` by default). Use `--no-http` on standalone adapter runs if another process already serves the API.

5. **Optional: install as a background service**:

   ```bash
   # Preview or install a macOS LaunchAgent
   uv run wechat-orca-bridge launchd
   uv run wechat-orca-bridge launchd --install
   ```

   For `wecom-run` / `feishu-run`, copy the plist or systemd unit examples in [README.zh-CN.md](README.zh-CN.md) and replace the placeholder paths and credentials.

## Routes

Default routes shipped by `default_routes()` (all can be overridden in `config.toml`):

| Inbound message | Resolved target | Notes |
| --- | --- | --- |
| Plain message, `/assistant`, `/personal`, `@assistant` | `bot:assistant` (route `default`) | Default entry point |
| `/work`, `@work` | `bot:work` (route `work`) | Work project routes |
| `/strategy`, `@strategy` | Worktree route `strategy` (`~/projects/strategy`) | Archives attachments to `research/competitors/` and asks the agent for a concise analysis |
| `@<any local bot name> <text>` | `bot:<name>` | Dynamic lookup via `orca bot list --json`; unknown names get a hint without waking an LLM |

Resolution precedence: explicit static prefix or `@BotName` → keyword → sender `user_routes` → bot `orca_bot` / `route` binding → global `default_route`.

Example custom route:

```toml
[routes.research]
target_type = "worktree"
prefixes = ["/research", "@research"]
keywords = []
agent = "claude"
worktree_selector = "path:/path/to/your/research-repo"
repo_path = "/path/to/your/research-repo"
ack_message = "Received, forwarding to research…"
description = "Research project route"
```

## CLI and HTTP API

CLI commands:

| Command | Purpose |
| --- | --- |
| `login` | QR-code login for personal WeChat (iLink Bot) |
| `status [--json] [--check-orca]` | Show account, config, HTTP API, and session state |
| `routes [--json]` | Show configured routes and cached Orca sessions |
| `run [-v]` | Run the iLink daemon plus any enabled WeCom / Feishu adapters and HTTP API |
| `send --to <id> --text ... [--file ...]` | Proactively send text or a file to a WeChat user |
| `launchd [--workdir ...] [--install]` | Preview or install a macOS LaunchAgent |
| `wecom-check [--json] [--check-orca]` | Validate WeCom bot configuration without connecting |
| `wecom-run [--config ...] [--no-http]` | Run only the WeCom adapter (and HTTP API) |
| `feishu-check [--json] [--check-orca]` | Validate Feishu bot configuration without connecting |
| `feishu-run [--config ...] [--no-http]` | Run only the Feishu adapter (and HTTP API) |

The loopback HTTP API is disabled unless `[http_api] enabled = true` and requires `Authorization: Bearer <bearer_token>` on `POST` endpoints:

| Endpoint | Purpose |
| --- | --- |
| `GET /health` | Health check, including configured/connected WeCom and Feishu bots |
| `POST /send` | Send text or a file to a WeChat user: `{"to": "<ilink_user_id>", "text": "...", "file_path": "..."}` |
| `POST /wecom/send` | Push markdown text to a WeCom conversation: `{"bot": "personal", "to": "<userid>", "chat_type": "single", "text": "..."}` |
| `POST /feishu/send` | Push text to a Feishu conversation: `{"bot": "personal", "to": "<open_id_or_chat_id>", "chat_type": "p2p", "text": "..."}` |

```bash
curl -X POST http://127.0.0.1:8789/send \
  -H "Authorization: Bearer <bearer_token>" \
  -H "Content-Type: application/json" \
  -d '{"to": "<ilink_user_id>", "text": "Background task finished"}'
```

## Tests

```bash
uv run pytest -v
```

The suite uses mock HTTP, WebSocket, and Orca CLI responses, so it never contacts real WeChat, WeCom, Feishu, or Orca services. It covers protocol parsing and frame building for all three adapters, configuration loading and validation, routing precedence, media decryption and downloads, session persistence, reply threading and fallbacks, proactive push endpoints, and CLI behavior.

## License

[MIT](LICENSE) © 2026 Chen Chen
