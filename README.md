# wechat-orca-bridge

English | [简体中文](README.zh-CN.md)

> **Disclaimer:** This is an unofficial community project, not affiliated with, endorsed by, or supported by Tencent or WeChat. It is built on the publicly documented Tencent iLink Bot / ClawBot protocol and may stop working if that protocol changes. Use at your own risk, and only with accounts you own or are authorized to use.

`wechat-orca-bridge` connects **personal WeChat (iLink Bot / ClawBot protocol)**, **WeCom AI bots (API mode / long connection)**, and **Feishu (Lark) self-built app bots (long connection)** to local **Orca** bots and project workspace sessions. Incoming messages, mentions, and attachments are routed to the right local agent session; agents can push progress and final results back to the chat. All three adapters share the same routing rules, inbox directory, deduplication store, and SQLite session map, so you can run one bridge or combine the adapters in a single process.

## Contents

- [Connect and use it in WeChat](#connect-and-use-it-in-wechat)
- [Configuration reference](#configuration-reference)
- [Architecture and data flow](#architecture-and-data-flow)
- [Features](#features)
- [Proactive push](#proactive-push)
- [WeCom AI bot](#wecom-ai-bot)
- [Feishu self-built app bot](#feishu-self-built-app-bot)
- [Background operation](#background-operation)
- [Troubleshooting FAQ](#troubleshooting-faq)
- [Tests](#tests)
- [License](#license)

---

## Connect and use it in WeChat

This section walks through the complete personal-WeChat setup in first-use order, from installation to sending your first message in WeChat.

### 1. Prerequisites

- **Python ≥ 3.12** (the project manages the virtualenv and dependencies with `uv`)
- **[uv](https://docs.astral.sh/uv/)**
- **A working local `orca` CLI on `PATH`**: the bridge uses it to list bots, launch workspace chats, and send/wait/read agent turns. Verify with `orca bot list --json`. If `orca` is not on `PATH`, set `ORCA_CLI_COMMAND=/path/to/orca`.
- **The WeChat mobile client** (to scan the login QR code)
- Optional: local Orca bots (`routes.*.bot_name` in `config.toml` must match names returned by `orca bot list --json`) and, if you use `/strategy`, the local project directory mapped to that worktree route

### 2. Install

```bash
git clone https://github.com/evanC92/wechat-orca-bridge.git
cd wechat-orca-bridge
uv sync
```

`uv sync` creates `.venv` and installs the locked dependencies. All commands below run from the project directory via `uv run wechat-orca-bridge ...`.

### 3. Prepare the configuration file

```bash
mkdir -p ~/.config/wechat-orca-bridge
cp config.example.toml ~/.config/wechat-orca-bridge/config.toml
chmod 600 ~/.config/wechat-orca-bridge/config.toml
```

The main config is always `~/.config/wechat-orca-bridge/config.toml` (override the directory with `WECHAT_ORCA_CONFIG_DIR`). [`config.example.toml`](config.example.toml) is the annotated template; every field is documented in the [configuration reference](#configuration-reference). **At minimum, check these before first use**:

1. **`allow_from` (personal WeChat allowlist)**
   - The list of `ilink_user_id` values allowed to message the bot. It is **fail-closed**: an empty list rejects everyone.
   - **Recommended**: after copying the example, change `allow_from = ["<your-ilink-user-id>"]` to `allow_from = []` *before* running `login`. On success, login automatically adds the scanning account's `ilink_user_id` to the allowlist and prints `白名单已自动初始化: allow_from = [...]`.
   - If you keep the example's non-empty placeholder, auto-seeding does **not** happen. After login, copy the printed `扫码用户 ID` (or `owner=...` from `status`) into `allow_from` manually.
2. **`routes` (routing and Orca bot names)**
   - `[routes.default].bot_name` defaults to `assistant` and `[routes.work].bot_name` defaults to `work`: change them to your local Orca bot names; `prefixes` defines the wake prefixes accepted in WeChat.
   - `[routes.strategy]` is a worktree route pointing at `~/projects/strategy` by default: change `worktree_selector` (`path:...`) and `repo_path` to your real project directory, or delete the whole `[routes.strategy]` section if unused.
3. **`[http_api].bearer_token` (proactive-push API auth)**
   - The example contains the placeholder `<replace-with-a-long-random-string>`. **Replace it with a long random string** (for example `openssl rand -hex 24`). Because the placeholder is non-empty, it is not auto-replaced.
4. **`[wecom]` / `[feishu]` (optional adapters)**
   - The example ships with `enabled = true` and placeholder credentials. If you only use personal WeChat, set both to `enabled = false` (or delete the sections); otherwise `run` tries to initialize them on startup and logs that the adapter was disabled. Fill them in only when you need those adapters.
5. Everything else can stay at its default: `inbox_dir`, `default_route = "default"`, `[poll]`, `[http_api].host`/`port`, and so on.

> If you skip this step and run `login` directly, the program generates a default `config.toml` (`allow_from = []`, default `default`/`work`/`strategy` routes, a random `bearer_token`, mode `0600`). You can edit it afterwards.

### 4. Bind WeChat (QR-code login)

```bash
uv run wechat-orca-bridge login

# If the terminal QR code is hard to scan, also export a PNG (parent directories are created):
uv run wechat-orca-bridge login --qr-out ~/Desktop/ilink-qr.png
```

What happens in the terminal:

1. The CLI prints `请使用微信扫描下方二维码完成 iLink Bot 绑定：`, an ASCII QR code, and `备用二维码链接: <QR content>`. With `--qr-out`, it also saves a PNG and prints `已导出二维码 PNG: <path>`.
2. Scan the QR code with WeChat on your phone and follow WeChat's prompts to confirm. **If WeChat asks for PIN verification**, the terminal prompts `请输入手机微信显示的数字：` — enter the number shown on your phone. A wrong digit produces `❌ 数字不匹配，请重新输入手机微信显示的数字：` and asks again.
3. Polling status is shown as `[iLink] ...`:
   - `等待扫码...`
   - `已扫码，请在手机微信上确认登录...`
   - `已扫码，正在重定向到目标机房...` (automatically switches to the returned IDC host and keeps polling)
   - `二维码已过期，正在刷新...` / `PIN 验证失败次数过多，正在刷新二维码...` (up to 3 QR codes are shown; if it still fails, the CLI exits with `登录失败: QR login stopped after 3 refreshes (expired)` or `(verify_code_blocked)`)
   - `登录已确认！`
   - Login waits up to 480 seconds (8 minutes) for confirmation; on timeout it reports `登录失败: QR login timed out waiting for confirmation.` If the bot is already bound, it reports `登录失败: Bot is already bound (binded_redirect); no new credentials issued.`
4. After a successful bind:
   - Credentials are written to `~/.config/wechat-orca-bridge/account.json` with mode `0600`, containing `bot_token`, `ilink_bot_id`, `ilink_user_id`, `base_url`, and `cdn_base_url`.
   - The CLI prints `✅ 微信 iLink Bot 登录成功！` along with the Bot ID, scanning user ID, API base, credential path, config path, and the allowlist.
   - If `allow_from` was empty, the scanning account's `ilink_user_id` is added automatically; all other senders are rejected by default (fail-closed).
5. Once bound, send a message directly to this bot conversation in WeChat. It is best to verify locally first (next step), then start the bridge.

### 5. Verify

```bash
uv run wechat-orca-bridge status --check-orca
uv run wechat-orca-bridge routes
```

- `status --check-orca` prints the config/data directories, inbox directory, login state (`微信登录:   已登录 (bot=..., owner=...)`, or a hint to run `login`), allowlist, HTTP API address, sync cursor, `Context Token 数`, active route sessions, and the local `Orca Bots` returned by `orca bot list --json`. Add `--json` for JSON output.
- `routes` prints each route's `prefixes -> target` (`bot:<name>` or `worktree:<selector>`) plus persisted session mappings; it also supports `--json`.

### 6. Start the bridge

```bash
uv run wechat-orca-bridge run

# Debug logging:
uv run wechat-orca-bridge run -v
```

`run` does the following:

- Starts the personal WeChat iLink long-poll loop (`getupdates`) and processes messages;
- Starts the WeCom / Feishu adapters in the same process if `[wecom]` / `[feishu]` are enabled and have usable bots;
- Starts the local loopback push HTTP API on `127.0.0.1:8789` if `[http_api].enabled = true`.

See [Background operation](#background-operation) for keeping it running.

**How WeChat iLink send/receive works (important)**:

- iLink Bot is a **long-poll receive + reply** model: `getupdates` receives messages and `sendmessage` replies. Every outbound message carries the `context_token` from the latest inbound message (the bridge caches it per user in `state.db`).
- It **cannot start a new conversation out of thin air**; it can only reply within conversations that have messaged it.
- Proactive push (CLI `send` / HTTP `/send`) relies on the cached `context_token` from that user's latest inbound message. After roughly **2 days** without a new inbound message from that user, the token may expire and `sendmessage` returns `ret=-2` (the CLI prints `发送失败: ...` and exits 1; HTTP `/send` returns 500 with an error JSON). **Fix: send any message to the bot in WeChat to refresh the `context_token`**, then retry the push; you can also pass `--context-token` explicitly.

### 7. Using it in WeChat

#### Send messages and routing

After binding, just send messages to the bot in WeChat — **no prefix is required** (the `default` route handles it). Default routes (`default_routes()`, all overridable in `config.toml`):

| Message sent in WeChat | Route | Target |
| --- | --- | --- |
| Plain message; `/assistant <text>`, `/personal <text>`, `@assistant <text>` | `default` (`bot`) | Orca bot `assistant` (`routes.default.bot_name`) |
| `/work <text>`, `@work <text>` | `work` (`bot`) | Orca bot `work` (`routes.work.bot_name`) |
| `/strategy <text>`, `@strategy <text>` | `strategy` (`worktree`) | Worktree `~/projects/strategy` (`routes.strategy.worktree_selector`, agent `claude`) |
| `@<any local Orca bot name> <text>` | Dynamic route `bot:<name>` | The bot of that name returned by `orca bot list --json` |
| Unknown `@<name> <text>` | — | Replies with a hint of available wake words without waking an LLM |

Routing details:

- **Prefix syntax**: case-insensitive; the prefix must be followed by whitespace, `:` / `：`, or the end of the message. Examples: `/work help me`, `/work：help me`, or a bare `/strategy`. A non-boundary prefix such as `/strategyxyz` falls through to the default route. Static prefixes are matched longest-first.
- **Resolution order** (personal WeChat `resolve_inbound_route`): static prefixes (both `/...` and `@...` in route `prefixes`) → leading `@BotName` (matched against route `bot_name` first, then dynamically via `orca bot list --json`) → route `keywords` → default route.
- **Dynamic `@BotName`**: matching is case-insensitive. Unknown names get a reply like `未找到名为 @<name> 的 Bot。... 常用唤醒词：/assistant、/work、/strategy（也支持 @Bot名）；不加前缀默认由 assistant 处理；发送 /routes 查看完整列表。` without waking an LLM. If `orca bot list` fails, it replies `⚠️ 查询本地 Orca Bot 列表失败（无法解析 @<name>）：...`.
- **`bot` routes**: on first use the bridge calls `orca bot chats --bot <bot_name> --json` to pick that bot's session (prefers `home: true` with empty or `owner` `homeOf`, otherwise the first open chat) and caches it; later turns for the same `(route, user)` reuse it. If the bot has no open chat, the error is `Bot '<name>' has no open chats.`
- **`worktree` routes**: on first use the bridge calls `orca agent launch --agent <agent> --worktree <worktree_selector> --surface chat --json` to open a new workspace chat and caches it; later turns reuse that session.
- **Session isolation**: the `(route, user)` mapping lives in `state.db`; WeCom / Feishu session keys include the platform and bot (`wecom:<bot>:<userid>`, `feishu:<bot>:<open_id>`), so bots and senders never share sessions.
- Each turn sends the constructed prompt with `orca agent send`, waits with `orca agent wait`, and reads the latest assistant reply with `orca agent read`. If it is still running after `[poll].wait_timeout_sec`, the bridge replies that the task is still processing in Orca.

#### Built-in commands (no LLM)

The following `/` commands are answered directly by the bridge and never wake Orca. Messages with attachments do not trigger built-in commands (they are routed as normal messages). They work in WeCom and Feishu too; there, `/new` without an argument resets the session of the bot's bound route. (Reply text is Chinese, as shipped.)

| Command | Purpose |
| --- | --- |
| `/help` | Shows built-in commands, quick wake prefixes, configured routes, and local Orca bots |
| `/routes` | Shows route rules (prefixes, keywords, targets) and local Orca bots |
| `/status` | Shows Bot ID, current user, inbox directory, HTTP push API, `-14` cooldown, and the current user's active Orca session mappings |
| `/new [route]` | Clears the cached session for that route; without an argument it resets `default` (or the bound route on WeCom/Feishu). Examples: `/new strategy`, `/new work`, `/new <BotName>`. Unknown routes reply `未找到路由 '<name>'。可用路由：...` |

#### Group chats

- **Personal WeChat (iLink)**: the adapter treats messages as one-to-one (user ↔ bot); the protocol fields are only `from_user_id` / `to_user_id`, and there is no group routing logic. It is meant for a direct conversation with your own bot.
- **WeCom / Feishu**: bots can be added to group chats; @ the corresponding bot in the group and use prefixes such as `/assistant`, `/work`, `/strategy` in the message body to switch routes. `@bot` placeholders are stripped; Feishu group messages that do not @ the bot are ignored; see the respective sections for details.

#### Attachments

- **Personal WeChat inbound**: images, files, video, and voice. Media is decrypted with AES-128-ECB (iLink CDN) and saved under `inbox/YYYY-MM-DD/<msg_id>_<filename>` (filenames are sanitized; duplicates get a numeric suffix). Quoted/replied message context (`ref_msg` title and text) is injected as `[引用消息上下文]`; voice is saved as `.silk` and, when the platform provides transcription text, injected as `[语音转文字]`. Local paths are included in the agent prompt under `[已解密保存的本地附件]`; failed downloads are skipped and logged as warnings.
- **Personal WeChat outbound**: replies longer than `[poll].text_chunk_limit` (default 2000 characters) are split automatically. Proactive push (`--file` / `/send` `file_path`) supports images (`.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, `.bmp`), videos (`.mp4`, `.mov`, `.m4v`, `.webm`, `.avi`), and other files; files are encrypted and uploaded to the CDN and sent as the appropriate media type. If `text` is also given, the text is sent first as a caption. Voice-item proactive push is not exposed.
- **WeCom inbound**: text, voice (transcription), mixed messages, image, file, and video. Media is decrypted using the official long-connection `url + aeskey` (AES-256-CBC) and saved under `inbox/YYYY-MM-DD/`. Download/decrypt failures reply `⚠️ 附件下载失败，暂时无法读取该附件：...`; unsupported or empty messages reply `已收到（消息类型: <type>），但暂不支持该类型或内容为空。` Outbound replies are streamed text/markdown; proactive push is text-only.
- **Feishu inbound**: text, rich text (`post`, including links/images/media), image, file, audio, video (`media`), and sticker. Resources are downloaded via the open-platform resource API into `inbox/YYYY-MM-DD/` and included in the prompt under `[已保存的本地附件]`; download failures reply with a warning. Outbound replies are text (auto-chunked); proactive push is text-only.
- Attachments are not just cloud links: they are decrypted to real local files and the local absolute path is given to the agent in the prompt.

#### Who can use it (allowlists and security)

- **Personal WeChat**: top-level `allow_from`. Fail-closed: messages from senders not in the list are dropped (logged as `Dropping unauthorized inbound message from='<id>'`, no reply). An empty `allow_from` rejects everyone (`run` prints a warning on startup). The `to` target of proactive push must also be in `allow_from`, or it fails / returns HTTP 403.
- **WeCom / Feishu**: each `[[wecom.bots]]` / `[[feishu.bots]]` has its own `allow_users`. Opposite to personal WeChat, **an empty `allow_users` means unrestricted**; when set, WeCom matches `userid` case-insensitively and Feishu matches any of the sender's `open_id` / `user_id` / `union_id`. Non-matching messages are dropped and logged.
- Prefer environment variables for secrets (`secret_env` / `app_secret_env`) over writing them into the config file. Keep `config.toml` and `account.json` at mode `0600`.

```text
WeChat message
   │
   ▼
wechat-orca-bridge ── allow_from check → cache context_token → decrypt/save attachments → dedup
   │
   ├─ built-in commands (/help /routes /status /new) → reply directly, no LLM
   │
   └─ route resolution (prefix > @BotName > keyword > default)
          ├─ bot route ──► Orca bot session (orca bot chats / agent send / wait / read)
          └─ worktree route ──► workspace session (orca agent launch → agent send / wait / read)
                 │
                 ▼
          reply sent back to WeChat with context_token (long text auto-chunked)
```

---

## Configuration reference

Config file: `~/.config/wechat-orca-bridge/config.toml` (`0600`). Override the directory with `WECHAT_ORCA_CONFIG_DIR`. If `config.toml` does not exist, most commands (`login`, `status`, `routes`, `run`, ...) create and save a default config (a random `bearer_token` is generated when missing). See [`config.example.toml`](config.example.toml) for the full annotated template.

### Top-level and core settings

| Key | Default / example | Description |
| --- | --- | --- |
| `allow_from` | `[]` | Personal WeChat allowlist (`ilink_user_id` list). Fail-closed: an empty list rejects all inbound messages and proactive-push targets |
| `inbox_dir` | `~/.local/share/wechat-orca-bridge/inbox` | Inbound attachment directory (`~` is expanded) |
| `default_route` | `"default"` | Route name used when nothing else matches |
| `route_tag` | unset | Optional; when set, iLink requests add an `SKRouteTag` header and `_cradle_hostname` query parameter (normally not needed) |
| `[http_api].enabled` | `true` | Whether to start the local loopback push HTTP API |
| `[http_api].host` | `"127.0.0.1"` | Bind address (loopback by default) |
| `[http_api].port` | `8789` | Listen port; only one process can bind it at a time |
| `[http_api].bearer_token` | random value if missing | `POST /send`, `/wecom/send`, `/feishu/send` require `Authorization: Bearer <token>`. The placeholder in the example is non-empty, so **replace it manually** after copying |
| `[poll].long_poll_timeout_ms` | `35000` | `getupdates` long-poll timeout; if the server returns `longpolling_timeout_ms`, the runtime adopts the new value |
| `[poll].wait_timeout_sec` | `600` (clamped 1–600) | `orca agent wait` timeout; on timeout the chat receives “task still processing in Orca” |
| `[poll].text_chunk_limit` | `2000` (min 200) | Chunk length for long WeChat text replies |
| `[poll].send_ack` | `true` | Whether to send an immediate ACK when the route has `ack_message` (all default routes do), when attachments are present, or for `worktree` routes (built-in commands never ACK) |

### `[routes.<name>]`

If `routes` is present in the config, it is used as configured; if empty, the built-in `default_routes()` (`default`, `work`, `strategy`) apply.

| Field | Default / example | Description |
| --- | --- | --- |
| `target_type` | `"bot"` or `"worktree"` (defaults to `"bot"` if omitted) | Route target type |
| `prefixes` | `["/assistant", "/personal", "@assistant"]` | Wake prefixes (may include both `/...` and `@...`); case-insensitive, longest prefix matched first |
| `keywords` | `[]` | Message matches if it contains any keyword (case-insensitive); lower priority than prefixes and `@BotName` |
| `bot_name` | `"assistant"` | Required for `target_type = "bot"`: local Orca bot name |
| `session_id` | unset | Optional fixed Orca session ID (`orca_session_id:` prefix optional); skips session lookup |
| `worktree_selector` | `"path:~/projects/strategy"` | For `target_type = "worktree"`, passed to `orca agent launch --worktree`; falls back to `path:<repo_path>` |
| `repo_path` | `"~/projects/strategy"` | Optional project path (used as-is; also used in the `strategy` route prompt's archive-dir hint) |
| `agent` | `"claude"` | Agent name passed to `--agent` when launching worktree chats |
| `ack_message` | e.g. `"已收到，正在转给 assistant 处理…"` | Immediate ACK text when a message arrives (skipped when `send_ack = false`) |
| `description` | e.g. `"默认路由到 assistant（默认入口）"` | Shown in `/help`, `/routes`, and the prompt header |
| `system_hint` | unset | Optional; appended to the agent prompt as `[附加指令]` |

WeCom (`[wecom]` / `[[wecom.bots]]`) and Feishu (`[feishu]` / `[[feishu.bots]]`) settings are listed in their sections; the complete example lives in [`config.example.toml`](config.example.toml).

Common environment variables:

| Variable | Purpose |
| --- | --- |
| `WECHAT_ORCA_CONFIG_DIR` | Override the config directory (default `~/.config/wechat-orca-bridge`) |
| `WECHAT_ORCA_DATA_DIR` | Override the data directory (default `~/.local/share/wechat-orca-bridge`) |
| `ORCA_CLI_COMMAND` | Path/command for the `orca` executable (default `orca`) |

---

## Architecture and data flow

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

```text
WeChat / WeCom / Feishu
        │  inbound message + attachments
        ▼
  wechat-orca-bridge ──► static prefix / @BotName / keywords / user_routes / bot binding / default route
        │                       │
        │                       ▼
        │                 Orca session (bot's Home/open chat, or a new worktree chat;
        │                  persisted per (route, user) in state.db)
        │                       │
        ▼                       │  CLI send or local loopback HTTP API
  inbox/YYYY-MM-DD/             ▼
  state.db (SQLite)      ◄── reply sent back to the original chat
```

### Directories and persisted files

- **Config directory** (default `~/.config/wechat-orca-bridge/`, overridable via `WECHAT_ORCA_CONFIG_DIR`):
  - `account.json` (`0600`): personal WeChat credentials `bot_token`, `ilink_bot_id`, `ilink_user_id`, `base_url`, `cdn_base_url`
  - `config.toml` (`0600`, auto-created when missing or copied from `config.example.toml`): allowlist, routes, HTTP API, `[wecom]`, `[feishu]`
- **Data directory** (default `~/.local/share/wechat-orca-bridge/`, overridable via `WECHAT_ORCA_DATA_DIR`):
  - `inbox/YYYY-MM-DD/<msg_id>_<filename>`: decrypted inbound images / files / videos / voice (shared by all adapters unless an adapter sets its own `inbox_dir`)
  - `state.db` (SQLite WAL):
    - `kv_state`: `get_updates_buf` long-poll cursor and `-14` cooldown deadline
    - `processed_messages`: deduplication (personal WeChat `msg:<message_id>`; WeCom `wecom:<bot>:<msgid>`; Feishu `feishu:<bot>:<message_id>`)
    - `context_tokens`: each user's latest `context_token` and update time
    - `route_sessions`: `(route_name, wechat_user_id) -> orca_session_id` multi-turn session map
  - `logs/`: bridge logs created by `launchd --install` (`bridge.stdout.log` / `bridge.stderr.log`)

### Orca CLI interaction

The bridge invokes the `orca` CLI as a subprocess (override the command with `ORCA_CLI_COMMAND`). Main commands used:

| Command | Purpose |
| --- | --- |
| `orca bot list --json` | `/help`, `/routes`, dynamic `@BotName` routing, `status --check-orca`, and `wecom-check`/`feishu-check --check-orca` |
| `orca bot chats --bot <name> --json` | Resolve the bot's Home Chat / open chat for `bot` routes |
| `orca agent launch --agent <agent> --worktree <selector> --surface chat --json` | Launch a new chat session for `worktree` routes |
| `orca agent send <session_id> <prompt> --json` | Send the constructed prompt to the session and return a `requestId` |
| `orca agent wait <request_id> --timeout <sec> --json` | Wait for the turn to finish (timeout capped at 600 seconds) |
| `orca agent read <session_id> --limit 50 --json` | Read session entries and extract the latest assistant reply for this turn |

If a cached session is closed or invalidated, `run_turn` clears the cache and resolves (or relaunches) once before resending.

---

## Features

- **Personal WeChat adapter (iLink Bot / ClawBot)**: `getupdates` long polling, QR-code login (including IDC redirect and PIN verification), automatic text chunking, CDN AES-128-ECB media transfer (inbound images/files/video/voice; proactive outbound images/video/files), quote and voice-transcription extraction.
- **WeCom AI bot adapter (API mode / long connection)**: subscribes over WebSocket with `BotID + Secret`, streams ACK and final replies, strips group `@` placeholders, decrypts AES-256-CBC media, deduplicates by `msgid`, and rate-limits per conversation.
- **Feishu self-built app bot adapter (long connection)**: receives `im.message.receive_v1` over the official WebSocket endpoint, replies through `POST /open-apis/im/v1/messages/:message_id/reply` so group replies stay in the same thread (`reply_in_thread`), handles `230071` / `230072` fallbacks, downloads message resources, and caches `tenant_access_token`.
- **Unified routing**: static prefixes, dynamic `@BotName` lookup, keywords, per-sender `user_routes`, bot `orca_bot` / `route` bindings, and a global default route, with clear precedence.
- **Persistent sessions**: each `(route, user)` pair reuses one Orca session; `/new [route]` clears a cached session; WeCom/Feishu sessions are namespaced per bot and platform.
- **Built-in commands**: `/help`, `/routes`, `/status`, `/new` answer immediately without waking an LLM.
- **Attachments on disk**: inbound images, files, video, and audio are saved under `inbox/YYYY-MM-DD/<msg_id>_<filename>` and included in the agent prompt with local paths.
- **Proactive push**: any local agent can send text or files back via the CLI or the bearer-token-protected loopback HTTP API.
- **Multi-bot, multi-user**: multiple WeCom/Feishu bots run concurrently in one process with isolated credentials and sessions.
- **Secret hygiene**: secrets are resolved from environment variables by preference, redacted in `repr`, logs, and check commands, and never written by the setup flow.

---

## Proactive push

Any local Orca bot or background task can push messages or files back to personal WeChat via the CLI or the local loopback HTTP API (and to WeCom / Feishu through their respective endpoints).

### Option A: CLI `send` (WeChat)

```bash
uv run wechat-orca-bridge send --to <ilink_user_id> --text "Task finished"
uv run wechat-orca-bridge send --to <ilink_user_id> --text-file /path/to/summary.md
uv run wechat-orca-bridge send --to <ilink_user_id> --file /path/to/report.png --text "Chart attached"
uv run wechat-orca-bridge send --text "Omit --to when allow_from has exactly one user"
uv run wechat-orca-bridge send --to <ilink_user_id> --text "Retry" --context-token <context_token>
```

- Options: `--to` (target `ilink_user_id`; optional when `allow_from` has exactly one user), `--text`, `--text-file` (reads UTF-8 file content; overrides `--text` when given), `--file` (optional local image/video/file; `--text` is sent first as a caption), `--context-token` (overrides the cached value).
- Requires an existing login (`account.json`), and the target must be in `allow_from`.
- On success, prints JSON to stdout: `{"ok": true, "to": "<id>", "sent_count": <messages>, "used_context_token": <bool>}`.
- On failure, prints `发送失败: <reason>` to stderr and exits 1; when not logged in it prints `错误：尚未登录微信 iLink Bot，请先运行 \`login\`。`.

### Option B: local loopback HTTP API

Started by `run` (or `wecom-run` / `feishu-run`) when `[http_api] enabled = true`; listens on `127.0.0.1:8789` by default. Every `POST` endpoint requires `Authorization: Bearer <bearer_token>` (token in `config.toml` under `[http_api].bearer_token`). `GET /health` needs no auth.

| Endpoint | Request body | Notes |
| --- | --- | --- |
| `GET /health` | — | Returns `{"ok": true, "bot_id": ..., "allow_from_count": N}`; when adapters are running it also includes `wecom_bots` / `wecom_connected_bots` and `feishu_bots` / `feishu_connected_bots` |
| `POST /send` | `{"to": "<ilink_user_id>", "text": "...", "file_path": "/path/to/file", "context_token": "..."}` | Sends to personal WeChat; if `to` is omitted and `allow_from` has one user, that user is used; at least one of `text` / `file_path` is required; returns `{"ok": true, "to": ..., "sent_count": N, "used_context_token": bool}` |
| `POST /wecom/send` | `{"bot": "personal", "chatid": "<userid-or-chatid>", "chat_type": "single" or "group" (or 1/2), "text": "markdown"}` | Sends to a WeCom conversation; `chatid` may also be `chat_id`/`to`; `bot` may also be `bot_name` and may be omitted when only one bot is enabled; text/markdown only |
| `POST /feishu/send` | `{"bot": "personal", "to": "<open_id-or-chat_id>", "chat_type": "p2p" or "group", "text": "..."}` | Sends to a Feishu conversation; `to` may also be `open_id`/`chat_id`/`receive_id`; `chat_type` selects `receive_id_type` (`p2p`/`single`/`open_id` → `open_id`; `group`/`chat_id` → `chat_id`; `user_id`/`union_id`/`email` passed through; omitted: `oc_` prefix → `chat_id`, otherwise `open_id`); text only |

```bash
# Health check
curl http://127.0.0.1:8789/health

# Push to personal WeChat
curl -X POST http://127.0.0.1:8789/send \
  -H "Authorization: Bearer <bearer_token>" \
  -H "Content-Type: application/json" \
  -d '{"to": "<ilink_user_id>", "text": "Background task finished"}'

# Push to WeCom (single chat; for a group use the chatid from the callback and chat_type group / 2)
curl -X POST http://127.0.0.1:8789/wecom/send \
  -H "Authorization: Bearer <bearer_token>" \
  -H "Content-Type: application/json" \
  -d '{"bot": "personal", "chatid": "<USERID>", "chat_type": "single", "text": "**Background task finished**"}'

# Push to Feishu (single chat; for a group use the group chat_id and chat_type group)
curl -X POST http://127.0.0.1:8789/feishu/send \
  -H "Authorization: Bearer <bearer_token>" \
  -H "Content-Type: application/json" \
  -d '{"bot": "personal", "to": "ou_xxxxxxxx", "chat_type": "p2p", "text": "Background task finished"}'
```

Responses and error codes (JSON shape `{"ok": false, "error": "..."}`):

- Auth failure: `401 {"error": "unauthorized"}` (missing/wrong `Authorization` or an empty `bearer_token`).
- Body is not a valid JSON object: `400 invalid_json` / `json_body_must_be_object` / `invalid_content_length`.
- `/send`: target not in `allow_from` → `403` (`Recipient '...' is not in allow_from`); missing file or invalid arguments → `400`; WeChat not configured (e.g. `wecom-run`/`feishu-run` without `account.json`) → `503 wechat_not_configured`; other errors → `500`.
- `/wecom/send` and `/feishu/send`: `file_path` / `file` → `400 file_push_not_supported_for_wecom` / `file_push_not_supported_for_feishu`; unknown bot → `404`; bot not connected / send failed → `503`; invalid parameters → `400`; adapter not running (endpoint not registered) → `404 not_found`.
- Unknown paths → `404 not_found`.

Notes:

- Personal WeChat `/send` and CLI `send` use the `context_token` cached in `state.db` from the target user's latest inbound message. After roughly 2 days without a new inbound message the token may expire and the API returns `ret=-2`; send any message to the bot in WeChat to refresh, then retry (or pass `context_token` explicitly).
- WeCom officially requires that the user has first messaged the bot in that conversation before the bot can push proactively; for single chats `chatid` is the user `userid`, and for groups it is the callback's `chatid`. Proactive push shares the per-conversation rate limit with replies (`max_sends_per_minute`, default 25; the official documented limit is 30 messages/minute and 1000/hour per conversation).
- `/send` supports `file_path`; `/wecom/send` and `/feishu/send` are text-only for now.
- Prompts for `bot` routes automatically include the push method (local HTTP API or `wechat-orca-bridge send`), so the agent can call it directly.

---

## WeCom AI bot

WeCom "智能机器人" supports **API mode → long connection (WebSocket)**: only `BotID + Secret` are needed — no public callback URL and no callback encryption. One WeCom bot corresponds to one long connection; multiple members can each create a bot and add them to the same group, routing `@bot` mentions or direct chats to their own Orca bots / sessions.

Official references:

- Long connection: <https://developer.work.weixin.qq.com/document/path/101463>
- Receive messages: <https://developer.work.weixin.qq.com/document/path/101842>
- WebSocket URL: `wss://openws.work.weixin.qq.com`

### 1. Create an AI bot in the WeCom admin console

1. Sign in to the WeCom admin console, go to 「智能机器人」→ create/select an intelligent bot (members can each create one).
2. On the bot configuration page, enable **「API 模式」** and choose **「长连接」** as the receive mode.
3. Save and record the bot's **BotID** and **Secret** (the long-connection secret; different from callback-mode Token/EncodingAESKey).
4. Note: **a given BotID can hold only one active long connection at a time**; a new subscription kicks the old connection (which receives `disconnected_event`). Run only one process per bot in production (use active/standby if you need HA, never dual-active).

### 2. Configure

Share `~/.config/wechat-orca-bridge/config.toml` with the personal WeChat bridge; see [`config.example.toml`](config.example.toml) for the full template. Core snippet:

```toml
[wecom]
enabled = true
ws_url = "wss://openws.work.weixin.qq.com"
heartbeat_interval_sec = 30
reconnect_base_delay_sec = 2.0
reconnect_max_delay_sec = 60.0
# Reuses the top-level inbox_dir by default; uncomment to override:
# inbox_dir = "~/.local/share/wechat-orca-bridge/inbox"
send_ack = true
ack_message = "Received, working on it…"
max_concurrent_tasks = 4
max_sends_per_minute = 25
http_api_enabled = true

# Bot 1: user A -> assistant
[[wecom.bots]]
name = "personal"
bot_id = "YOUR_WECOM_BOT_ID_1"
secret_env = "WECOM_SECRET_PERSONAL"   # or secret = "..." directly (not recommended)
orca_bot = "assistant"                  # bind any local Orca bot, or use route = "default"
agent = "claude"
mention_names = ["assistant-bot"]       # group @ placeholder names (one or more)
allow_users = []                        # empty = unrestricted; otherwise an allowlist of userids
ack_message = "Received, forwarding to assistant…"
welcome_message = "Hi, I'm the assistant. Send a message to get started."

# Per-sender override inside the same bot (orca_bot or route)
[[wecom.bots.user_routes]]
userid = "USER_TWO_ID"
orca_bot = "work"

# Bot 2: user B -> work
[[wecom.bots]]
name = "work"
bot_id = "YOUR_WECOM_BOT_ID_2"
secret_env = "WECOM_SECRET_WORK"
orca_bot = "work"
route = "work"
agent = "antigravity"
mention_names = ["work-bot"]
allow_users = ["USER_TWO_ID"]
welcome_message = "Hi, I'm the work assistant."

[[wecom.bots.user_routes]]
userid = "USER_ONE_ID"
orca_bot = "assistant"
```

Fields:

- Top-level `[wecom]`: `enabled` (defaults to true when bots exist), `ws_url`, `heartbeat_interval_sec` (default 30), `reconnect_base_delay_sec` / `reconnect_max_delay_sec` (default 2 / 60), `connect_timeout_sec` (default 10), `recv_timeout_sec` (default 1), `text_chunk_limit` (default 2000), `max_concurrent_tasks` (per-bot concurrency, default 4), `max_sends_per_minute` (per-conversation sliding window, default 25, 0 disables), `send_ack`, `ack_message`, `inbox_dir`, `http_api_enabled` (default true).
- `[[wecom.bots]]`: `name` (used by `/wecom/send` and for session isolation), `bot_id` / `bot_id_env`, `secret` / `secret_env`, `orca_bot`, `route` (bind an existing static route name such as `default` / `work` / `strategy`), `agent`, `enable` (default true), `mention_names`, `allow_users`, `ack_message`, `welcome_message`, `user_routes` (each supports `userid`, `orca_bot`, `route`, `agent`).
- Credential lookup order: `bot_id` / `secret` fields > `bot_id_env` / `secret_env` variables > `WECOM_BOT_ID_<BOT_NAME_UPPER>` / `WECOM_SECRET_<BOT_NAME_UPPER>` (non-alphanumeric characters in the name become `_`) > `WECOM_BOT_ID` / `WECOM_SECRET`. You can also configure no `[wecom.bots]` at all and rely on `WECOM_BOT_ID` + `WECOM_SECRET` (optionally `WECOM_BOT_NAME`, `WECOM_ORCA_BOT`) for a single bot. Secrets never appear in logs, `wecom-check` output, or object `repr`.
- An empty `allow_users` allows any sender; otherwise only listed `userid` values (case-insensitive) are allowed, and other messages are dropped silently with a `Dropping unauthorized WeCom message` log.
- When both `orca_bot` and `route` are set, `route` is resolved first (matching a static route name or a route's `bot_name`); if it does not match, `orca_bot` is used; if neither resolves, the global default route applies.

Validate configuration (**does not connect to real WeCom**):

```bash
uv run wechat-orca-bridge wecom-check --config ~/.config/wechat-orca-bridge/config.toml
uv run wechat-orca-bridge wecom-check --json --check-orca
```

`wecom-check` validates duplicate bot names, missing BotID/Secret, `route` / `user_routes`, and dependencies, and reports `errors` / `warnings`. It exits 1 when there are errors.

### 3. Run

```bash
# Run only the WeCom adapter (also starts the local HTTP API for /wecom/send per config.toml;
# if a personal WeChat account.json exists, /send is exposed too)
uv run wechat-orca-bridge wecom-run --config ~/.config/wechat-orca-bridge/config.toml
uv run wechat-orca-bridge wecom-run --config ~/.config/wechat-orca-bridge/config.toml -v
```

Alternatively set `[wecom] enabled = true` and keep using `uv run wechat-orca-bridge run`: one process runs personal WeChat polling + WeCom long connections and shares `127.0.0.1:8789` for `/send` and `/wecom/send`. **Running `run` and `wecom-run` together makes both compete for the same HTTP port**, so pick one; add `--no-http` to `wecom-run` if you only need WeCom without the HTTP API.

### 4. Test in direct chat / group chat

1. Create a group in WeCom and add the bot, or open a direct chat with the bot.
2. Direct messages go to the bound `orca_bot` (for example `assistant`) or the configured `route` / `orca_bot`; sessions are isolated as `wecom:<bot_name>:<userid>`.
3. In group chat, `@the-bot <text>` triggers the bot's callback. `@bot` placeholder text in the body is stripped (matching `mention_names` and the bot `name`; a leading `@token` that does not match a configured route bot name is also stripped in groups). You can keep using `/assistant`, `/work`, `/strategy` prefixes to switch routes.
4. Route precedence: explicit `/assistant`, `/work`, `/strategy` prefixes or `@BotName` > keywords > sender `user_routes` > bot `orca_bot` / `route` binding > global default route.
5. Built-in commands are supported just like personal WeChat: `/help`, `/routes`, `/status`, `/new [route]`; `/new` without an argument clears the session cache under the bound route for that WeCom user.
6. Inbound images / files / video are decrypted using the official long-connection `url + aeskey` (AES-256-CBC, IV = first 16 bytes of aeskey, PKCS#7 padding) and saved to `inbox/<date>/<msgid>_<filename>`, then attached to the agent prompt; download/decrypt failures degrade gracefully with a direct reply.
7. Deduplication: `msgid` is deduplicated idempotently in `state.db` as `wecom:<bot_name>:<msgid>`. The read thread sends a fast downlink ACK (streaming `finish=false`), then hands the slow work to a per-bot thread pool (`max_concurrent_tasks`); turns within a conversation are serialized and outbound sends are rate-limited per conversation (`max_sends_per_minute`).

### 5. Proactive push (`/wecom/send`)

The loopback HTTP API provides `POST /wecom/send` (Bearer token = `[http_api].bearer_token`) to send markdown text by configured bot name and conversation; existing WeChat `POST /send` behavior is unchanged. See [Proactive push](#proactive-push) for request fields and error codes.

```bash
# Single chat: chatid = userid, chat_type=1 (or "single")
curl -X POST http://127.0.0.1:8789/wecom/send \
  -H "Authorization: Bearer <bearer_token>" \
  -H "Content-Type: application/json" \
  -d '{"bot": "personal", "chatid": "<USERID>", "chat_type": "single", "text": "**Background task finished**"}'

# Group chat: chatid = group callback chatid, chat_type=2 (or "group")
curl -X POST http://127.0.0.1:8789/wecom/send \
  -H "Authorization: Bearer <bearer_token>" \
  -H "Content-Type: application/json" \
  -d '{"bot": "work", "chatid": "<CHATID>", "chat_type": 2, "text": "Daily report ready"}'
```

Notes:

- The platform requires that the user has first sent a message to the bot in that conversation before proactive push works; `chatid` is the user `userid` for single chats and the callback `chatid` for groups.
- Proactive push and replies share the rate limit (`max_sends_per_minute`, default 25/minute/conversation; official documented limit: 30/minute and 1000/hour per conversation).
- `/wecom/send` currently supports text (markdown) only; passing `file_path` returns `400 file_push_not_supported_for_wecom`. Outbound files/images would require the `aibot_upload_media_init/chunk/finish` chunked upload to obtain a `media_id`, which is not implemented.
- `/health` includes `wecom_bots` and `wecom_connected_bots` for liveness checks.

### 6. Keeping it running

Single-process mode (recommended): enable `[wecom]` in `config.toml`, keep using `run`, and install the LaunchAgent via `uv run wechat-orca-bridge launchd --install` (or adapt the systemd example in [Background operation](#background-operation) to run `run`).

To run only the WeCom adapter, use the `wecom-run` LaunchAgent / systemd templates in [Background operation](#background-operation).

### Protocol implementation and points to verify on a real tenant

The long-connection protocol layer is abstracted as a testable `WeComTransport` (the real implementation uses `websockets`; tests use a mock transport) and follows public official fields without inventing private commands. The following details are not fully documented publicly (some pages require an admin login), so **verify them on your first real WeCom integration**:

1. **Message body structure**: page `101842` returns an empty shell unless logged into the WeCom admin console. The current implementation follows the long-connection doc examples: `text.content`, `image/file/video` with `url` + `aeskey`, `mixed.msg_item`, and `voice.content` (plus `text`), with tolerance for `filename`/`file_name`/`name` and `msg_item`/`items`. Verify whether `file` includes a filename field, the `mixed` item structure, and the `voice` text field name.
2. **`aeskey` encoding and padding**: the docs describe AES-256-CBC, IV = first 16 bytes of the key, PKCS#7 padding to a multiple of 32 bytes, but do not state whether `aeskey` is base64 or hex. Both are accepted, and 1..32-byte padding is tolerated. Verify the real format.
3. **Callback receipt semantics**: the long-connection docs do not say whether `aibot_msg_callback` needs an explicit ACK frame; no ACK command is invented. Instead: a non-blocking read loop immediately sends a streaming `aibot_respond_msg` (`finish=false`) ACK with the same `req_id`, and after async processing sends the final reply with the same `stream.id` and `finish=true`. If the platform requires a callback ACK in practice, add it according to the real fields.
4. **Group `@` placeholder format**: the official example is `"@RobotA hello robot"`. The implementation first strips `mention_names`, then strips a leading `@token` in groups that is not a configured route `@BotName`. Verify whether placeholders use the bot display name or other text.
5. **Command responses and reconnects**: responses to `aibot_subscribe` / `ping` / `aibot_respond_msg` / `aibot_send_msg` are correlated via `headers.req_id` and log `errcode/errmsg`; connection errors reconnect with exponential backoff, and `disconnected_event` triggers a reconnect (remember single-bot multi-instance kicks). Verify the 30-second heartbeat and reconnect behavior against production.
6. **Proactive push `chat_type`**: per the docs, single chat uses `chatid=userid` + `chat_type=1`, group uses `chatid=callback chatid` + `chat_type=2`; when omitted the field is left out for server-side detection. Verify single/group handling.
7. **Outbound files/images/voice/video**: require `aibot_upload_media_init` → `aibot_upload_media_chunk` → `aibot_upload_media_finish` to obtain a `media_id`, which is not implemented; only markdown text proactive push and streamed text replies are supported.

---

## Feishu self-built app bot

Feishu self-built app bots receive `im.message.receive_v1` events over the official **WebSocket long connection**, with no public callback URL; they exchange `App ID + App Secret` for `tenant_access_token` to call open-platform APIs. Each bot has its own long connection; multiple bots run concurrently in one process, and multiple members can each create a Feishu app, add them to the same group, and route `@bot` mentions or direct chats to their own Orca bots / sessions.

Official docs: <https://open.feishu.cn/document> (developer console: <https://open.feishu.cn/app>).

### 1. Create a tenant and invite members

1. Create (or reuse) a Feishu tenant/team (self-built apps are only available to members of that tenant).
2. Invite all members who will use the bots into the same tenant so they share the same tenant.
3. Both desktop and mobile Feishu can search for self-built bots, open direct chats, and add them to groups.

### 2. Create a self-built app and enable the bot capability

Repeat for each bot (e.g. `assistant`, `work`):

1. Open <https://open.feishu.cn/app> → create a custom (self-built) app, set a name (e.g. `assistant`), icon, etc.
2. Open the app → 「凭证与基础信息」 and record **App ID** and **App Secret** (keep the secret in environment variables, not in the repo).
3. Go to 「添加应用能力」 → add **机器人**.

### 3. Configure permissions

In 「权限管理」, enable and request these scopes (console wording may vary; use the actual scope names):

- `im:message`: get and send direct/group messages
- `im:message:send_as_bot`: send as the app (replies and proactive push)
- `im:message.p2p_msg:readonly`: read direct messages sent to the bot
- `im:message.group_at_msg:readonly`: receive group messages that @ the bot
- `im:resource`: download images, files, and other message resources
- Optional: `im:chat:readonly` (read group info), `contact:user.base:readonly` (if you need user_id to identify senders)

### 4. Configure event subscription (long connection)

1. Go to 「事件与回调」→「事件配置」.
2. Choose **使用长连接接收事件** (not 「将事件发送至开发者服务器」).
3. Add the event **接收消息 v2.0**, event type `im.message.receive_v1`.
4. Save. If the console asks to verify the long connection, you can first run `feishu-run` locally so the client connects, then save (or follow the console prompts).

### 5. Publish a version

1. Go to 「版本管理与发布」→ create a version → request release (self-built apps usually need admin approval; if you are the admin you can approve directly).
2. After changing permissions or event subscriptions, create and publish a new version for the changes to take effect.

### 6. Configure environment variables and `config.toml`

Put each app's App Secret into environment variables (recommended: `~/.config/wechat-orca-bridge/feishu.env`, mode `0600`):

```bash
export FEISHU_APP_SECRET_PERSONAL='<App Secret of user A's app>'
export FEISHU_APP_SECRET_WORK='<App Secret of user B's app>'
```

Credential lookup order (secrets are never printed in logs or check output):

- App ID: `app_id` field > `app_id_env` variable > `FEISHU_APP_ID_<BOT_NAME_UPPER>` / `FEISHU_BOT_ID_<BOT_NAME_UPPER>` > `FEISHU_APP_ID` / `FEISHU_BOT_ID`
- App Secret: `app_secret` field > `app_secret_env` variable > `FEISHU_APP_SECRET_<BOT_NAME_UPPER>` / `FEISHU_SECRET_<BOT_NAME_UPPER>` > `FEISHU_APP_SECRET` / `FEISHU_SECRET`
- If `config.toml` has no `[feishu]` (or no bots in it) and `FEISHU_APP_ID` (or `FEISHU_BOT_ID`) + `FEISHU_APP_SECRET` (or `FEISHU_SECRET`) are set, a single-bot config is generated automatically (tune with `FEISHU_BOT_NAME`, `FEISHU_ORCA_BOT`, `FEISHU_MENTION_NAMES`)

Append to `~/.config/wechat-orca-bridge/config.toml` (full template in [`config.example.toml`](config.example.toml)):

```toml
[feishu]
enabled = true
base_url = "https://open.feishu.cn"   # International Lark: https://open.larksuite.com
heartbeat_interval_sec = 30
reconnect_base_delay_sec = 2.0
reconnect_max_delay_sec = 60.0
# Reuses the top-level inbox_dir by default; uncomment to override:
# inbox_dir = "~/.local/share/wechat-orca-bridge/inbox"
send_ack = true
ack_message = "Received, working on it…"
text_chunk_limit = 2000              # long replies are split automatically
max_concurrent_tasks = 4
max_sends_per_minute = 0             # 0 disables local sliding-window rate limiting
http_api_enabled = true              # whether feishu-run exposes the local HTTP API (incl. /feishu/send)

# Bot 1: user A's Feishu app, routes to assistant by default
[[feishu.bots]]
name = "personal"
app_id = "cli_xxxxxxxxxxxxxxxx"      # user A's self-built app App ID
app_secret_env = "FEISHU_APP_SECRET_PERSONAL"
orca_bot = "assistant"
agent = "claude"
mention_names = ["assistant-bot"]    # group @ display names (one or more)
allow_users = []                     # empty = unrestricted; open_id / user_id / union_id allowlist
ack_message = "Received, forwarding to assistant…"
welcome_message = "Hi, I'm the assistant. Send a message to get started."
# Optional: skip bot/v3/info lookup and set the bot's own open_id directly
# bot_open_id = "ou_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"

# Per-sender override by open_id / user_id / union_id
[[feishu.bots.user_routes]]
open_id = "ou_user_two_open_id"
orca_bot = "work"

# Bot 2: user B's Feishu app, routes to work by default; can also bind with route = "work"
[[feishu.bots]]
name = "work"
app_id = "cli_yyyyyyyyyyyyyyyy"      # user B's self-built app App ID
app_secret_env = "FEISHU_APP_SECRET_WORK"
orca_bot = "work"
route = "work"
agent = "antigravity"
mention_names = ["work-bot"]
allow_users = ["ou_user_two_open_id"]
welcome_message = "Hi, I'm the work assistant."

[[feishu.bots.user_routes]]
open_id = "ou_user_one_open_id"
orca_bot = "assistant"
```

Fields:

- Top-level `[feishu]`: `enabled` (default true when bots exist), `base_url` (default `https://open.feishu.cn`), `heartbeat_interval_sec` (default 30), `reconnect_base_delay_sec` / `reconnect_max_delay_sec` (default 2 / 60), `connect_timeout_sec` (default 10), `recv_timeout_sec` (default 1), `request_timeout_sec` (default 15), `text_chunk_limit` (default 2000), `max_concurrent_tasks` (default 4), `max_sends_per_minute` (default 0 = unlimited), `send_ack`, `ack_message`, `inbox_dir`, `http_api_enabled` (default true).
- `[[feishu.bots]]`: `name`, `app_id` / `app_id_env`, `app_secret` / `app_secret_env`, `bot_open_id` (optional), `orca_bot`, `route`, `agent`, `enable` (default true), `mention_names`, `allow_users`, `ack_message`, `welcome_message`, `user_routes`.
- Each `[[feishu.bots]]` has its own long connection and `tenant_access_token`; `name` is used by `/feishu/send` (`bot` field) and for session isolation.
- `orca_bot` binds an Orca bot name directly; `route` binds a static route in `[routes]` (e.g. `default`, `work`, `strategy`). When both are set, `route` takes priority as the route name.
- `[[feishu.bots.user_routes]]` matches the sender by any of `open_id` / `openid` / `userid` / `user_id` / `union_id`; precedence: explicit `/assistant` `/work` `/strategy` prefixes or `@BotName` > sender `user_routes` > bot `orca_bot` / `route` > global default route.
- An empty `allow_users` allows any member who can reach the app; otherwise a sender is allowed if any of their `open_id` / `user_id` / `union_id` matches, and other messages are dropped silently with a `Dropping unauthorized Feishu message` log.
- `mention_names` identifies group @ mentions. Even if empty, the bot's own `open_id` (fetched via `GET /open-apis/bot/v3/info` at startup and cached, or set explicitly with `bot_open_id`) is matched against `mentions[].id`. If the bot `open_id` is unavailable and `mention_names` does not match either, a best-effort fallback treats the leading/first mention placeholder as the bot. Group messages that do not @ the bot are ignored; other mentions are kept as `@Name` and opaque `@_user_1` placeholders are never sent to the agent.
- Inbound images / files / audio / video are downloaded via `GET /open-apis/im/v1/messages/{message_id}/resources/{file_key}?type=image|file` into the shared `inbox/YYYY-MM-DD/` and added to the prompt under `[已保存的本地附件]`; download failures reply with a warning instead of failing silently.

### 7. Validate and run

```bash
# Static validation (does not connect to real Feishu): bot names, App ID/Secret, route bindings
uv run wechat-orca-bridge feishu-check --config ~/.config/wechat-orca-bridge/config.toml
uv run wechat-orca-bridge feishu-check --config ~/.config/wechat-orca-bridge/config.toml --json
uv run wechat-orca-bridge feishu-check --config ~/.config/wechat-orca-bridge/config.toml --check-orca

# Run only the Feishu adapter (also starts the local HTTP API for /feishu/send per config.toml;
# if a personal WeChat account.json exists, /send is exposed too)
uv run wechat-orca-bridge feishu-run --config ~/.config/wechat-orca-bridge/config.toml
uv run wechat-orca-bridge feishu-run --config ~/.config/wechat-orca-bridge/config.toml -v
uv run wechat-orca-bridge feishu-run --config ~/.config/wechat-orca-bridge/config.toml --no-http

# Or run in the same process with WeChat / WeCom: enable [feishu] in config.toml and run:
uv run wechat-orca-bridge run
```

`run` starts the Feishu adapter automatically when `[feishu] enabled = true` with enabled bots, concurrently with personal WeChat polling and WeCom long connections. `feishu-run` and `wecom-run` can run as separate processes or be merged into `run` (only one process can bind the HTTP API port).

### 8. Test in direct chat / group chat

1. **Direct chat**: search for the bot name (e.g. `assistant`) in Feishu → send a message such as `今天有什么日程`. You should receive an ACK quickly (`已收到，正在处理…` or the bot's `ack_message`), followed by the agent's final reply. `/help`, `/routes`, `/status`, `/new` are answered directly by built-in commands without waking an LLM and without ACK.
2. **Group chat**: create a group and add the bots (group settings → Bots → Add bot):
   - `@assistant help me review this` → routes to `assistant`;
   - `@work organize the notes` → routes to `work`;
   - Normal group chatter that does not @ a bot never triggers bots; when multiple bots are in the same group, Feishu only delivers the event to the bot that was @-mentioned.
3. **Session isolation**: session key is `feishu:<bot_name>:<sender open_id>`; bots, senders, and routes each keep their own sessions. The same `message_id` is deduplicated in SQLite.
4. **Reply path and threads**: ACKs, built-in command replies, final replies, and long-text chunks all go through the official reply API `POST /open-apis/im/v1/messages/:message_id/reply` (instead of posting new top-level messages with `im/v1/messages`).
   - **Groups**: `reply_in_thread: true` with the triggering `message_id` as target, so ACK and final reply (including chunks) land in the same thread.
   - **Messages already in a thread**: prefer `root_id` as the path `message_id` to continue the existing thread; otherwise use `parent_id`; if the event only has `thread_id`, resolve the root message via `GET /open-apis/im/v1/messages?container_id_type=thread&container_id=<thread_id>&sort_type=ByCreateTimeAsc&page_size=1` and reply to the root; fall back to the triggering message if none resolves.
   - **Direct chat (p2p)**: also replies via the reply API to the original message, with `reply_in_thread: false`.
   - **Fallbacks**: if Feishu returns `230071` (group does not support threaded replies) or `230072` (aggregated message cannot be replied in thread), log it and retry with `reply_in_thread: false` as documented; other reply API failures log an error and fall back to sending directly to `chat_id` / `open_id` so messages are not silently lost.

### 9. Proactive push (`/feishu/send`)

The loopback HTTP API provides `POST /feishu/send` (Bearer token = `[http_api].bearer_token`); existing `/send` and `/wecom/send` behavior is unchanged:

```bash
# Direct chat: to = user open_id, chat_type=p2p (or open_id)
curl -X POST http://127.0.0.1:8789/feishu/send \
  -H "Authorization: Bearer <bearer_token>" \
  -H "Content-Type: application/json" \
  -d '{"bot": "personal", "to": "ou_xxxxxxxx", "chat_type": "p2p", "text": "Background task finished"}'

# Group chat: to = group chat_id, chat_type=group (or chat_id)
curl -X POST http://127.0.0.1:8789/feishu/send \
  -H "Authorization: Bearer <bearer_token>" \
  -H "Content-Type: application/json" \
  -d '{"bot": "work", "to": "oc_xxxxxxxx", "chat_type": "group", "text": "Daily report ready"}'
```

Notes:

- `bot` is the `name` in `[[feishu.bots]]` (optional when only one bot is enabled); `to` may also be passed as `open_id` / `chat_id` / `receive_id`.
- `chat_type`: `p2p` / `single` / `open_id` → `receive_id_type=open_id`; `group` / `chat_id` → `chat_id`; `user_id` / `union_id` / `email` passed through. When omitted, targets starting with `oc_` use `chat_id`, otherwise `open_id`.
- Text longer than `text_chunk_limit` (default 2000 characters) is split automatically. `/feishu/send` is text-only; `file_path` / `file` returns `400 file_push_not_supported_for_feishu`.
- Unknown bots return `404`, invalid parameters `400`, Feishu API failures `503`. `/health` includes `feishu_bots` and `feishu_connected_bots`.

### 10. Keeping it running

Single-process mode (recommended): enable `[feishu]` in `config.toml` and keep using `run` with `launchd` / `launchd --install`; no extra plist or service is needed.

To run only the Feishu adapter, use the `feishu-run` LaunchAgent / systemd templates in [Background operation](#background-operation).

### Protocol implementation and real-device notes

- Long connection and REST calls follow official open-platform APIs: `POST /open-apis/auth/v3/tenant_access_token/internal` (token cached until expiry; invalid-token errors refresh and retry once), `GET /open-apis/bot/v3/info`, `POST /open-apis/im/v1/messages?receive_id_type=...` (proactive push / fallback send), `POST /open-apis/im/v1/messages/{message_id}/reply` (reply to the original message; groups use `reply_in_thread: true`), `GET /open-apis/im/v1/messages?container_id_type=thread&container_id={thread_id}` (resolve thread root), and `GET /open-apis/im/v1/messages/{message_id}/resources/{file_key}?type=...`.
- Long-connection endpoint discovery uses `POST {base_url}/callback/ws/endpoint`; frames use the official `lark-oapi` protobuf `Frame` and event parsing reuses the official `EventDispatcherHandler`; heartbeat uses `type=ping/pong` control frames and event handling replies with a `{"code":200}` ACK frame. The official `lark.ws.Client` uses a module-level global asyncio loop and cannot run multiple bots in one process, so this adapter uses a per-bot synchronous WebSocket transport while reusing the official protocol types and dispatcher; multiple bots can be online at once. Reconnects use exponential backoff (default 2s base, 60s cap) and reset on success.
- Verify on your first real Feishu integration:
  1. The app version is published and permissions are active; the event subscription mode is 「使用长连接接收事件」 with `im.message.receive_v1` added.
  2. Group `mentions[]` structure and display names match `mention_names`; if not, configure `bot_open_id` or ensure the `open_id` returned by `bot/v3/info` matches.
  3. Image/file/audio/video `message_type` and `content` fields, `resources` download with `type=image|file`, and `Content-Type` behave as expected; group ACK/final replies via the reply API + `reply_in_thread: true` land inside the triggering message's thread (if a group does not support threaded replies, confirm the `230071` fallback is logged clearly).
  4. Bot mention, added-to-group, and removed-from-group events, `chat_type` (`p2p` / `group`), `sender.sender_type` (app's own messages are ignored), and `sender_id` fields.
  5. Message rate limits, long-reply chunking (`text_chunk_limit`), and `tenant_access_token` refresh; if you need a proxy or international Lark, set `base_url = "https://open.larksuite.com"` and make sure WS and Open API are reachable.
  6. Unit tests use mock HTTP/events/WebSocket only and never connect to real Feishu; never commit real secrets to the repo or `config.toml`.

---

## Background operation

### macOS (launchd)

For personal WeChat (and WeCom/Feishu enabled in the same process), generate a LaunchAgent with the CLI:

```bash
# Preview the plist without writing it
uv run wechat-orca-bridge launchd

# Write ~/Library/LaunchAgents/com.example.wechat-orca-bridge.plist
uv run wechat-orca-bridge launchd --install

# Optionally specify the project working directory (locates .venv/bin/wechat-orca-bridge)
uv run wechat-orca-bridge launchd --install --workdir /path/to/wechat-orca-bridge

# Start / stop
launchctl load -w ~/Library/LaunchAgents/com.example.wechat-orca-bridge.plist
launchctl unload -w ~/Library/LaunchAgents/com.example.wechat-orca-bridge.plist
```

The generated plist:

- Uses `Label` `com.example.wechat-orca-bridge` and runs `wechat-orca-bridge run`;
- Sets `RunAtLoad` and `KeepAlive` to true;
- Writes logs to `~/.local/share/wechat-orca-bridge/logs/bridge.stdout.log` and `bridge.stderr.log`;
- Copies the current shell `PATH` into `EnvironmentVariables.PATH` — generate it from a shell where `orca` is found, or edit the plist `PATH` afterwards.

To run only the WeCom or Feishu adapter, create separate LaunchAgents manually (replace `/path/to/your/home` with your absolute home directory — launchd plists do not expand `~`; alternatively run `launchd --install` and edit the result):

`~/Library/LaunchAgents/com.example.wechat-orca-bridge-wecom.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.example.wechat-orca-bridge-wecom</string>
  <key>ProgramArguments</key>
  <array>
    <string>/path/to/your/home/projects/wechat-orca-bridge/.venv/bin/wechat-orca-bridge</string>
    <string>wecom-run</string>
    <string>--config</string>
    <string>/path/to/your/home/.config/wechat-orca-bridge/config.toml</string>
  </array>
  <key>WorkingDirectory</key><string>/path/to/your/home/projects/wechat-orca-bridge</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/path/to/your/home/.local/share/wechat-orca-bridge/logs/wecom.stdout.log</string>
  <key>StandardErrorPath</key><string>/path/to/your/home/.local/share/wechat-orca-bridge/logs/wecom.stderr.log</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    <!-- You can also put WECOM_SECRET_* here, or provide them in the environment -->
  </dict>
</dict>
</plist>
```

For `~/Library/LaunchAgents/com.example.wechat-orca-bridge-feishu.plist`, change the label to `com.example.wechat-orca-bridge-feishu`, use `feishu-run`, and name the logs `feishu.stdout.log` / `feishu.stderr.log`, adding `FEISHU_APP_SECRET_PERSONAL` / `FEISHU_APP_SECRET_WORK` to `EnvironmentVariables`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.example.wechat-orca-bridge-feishu</string>
  <key>ProgramArguments</key>
  <array>
    <string>/path/to/your/home/projects/wechat-orca-bridge/.venv/bin/wechat-orca-bridge</string>
    <string>feishu-run</string>
    <string>--config</string>
    <string>/path/to/your/home/.config/wechat-orca-bridge/config.toml</string>
  </array>
  <key>WorkingDirectory</key><string>/path/to/your/home/projects/wechat-orca-bridge</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/path/to/your/home/.local/share/wechat-orca-bridge/logs/feishu.stdout.log</string>
  <key>StandardErrorPath</key><string>/path/to/your/home/.local/share/wechat-orca-bridge/logs/feishu.stderr.log</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    <key>FEISHU_APP_SECRET_PERSONAL</key><string>replace with user A app App Secret</string>
    <key>FEISHU_APP_SECRET_WORK</key><string>replace with user B app App Secret</string>
  </dict>
</dict>
</plist>
```

```bash
mkdir -p ~/.local/share/wechat-orca-bridge/logs
launchctl load -w ~/Library/LaunchAgents/com.example.wechat-orca-bridge-wecom.plist
launchctl unload -w ~/Library/LaunchAgents/com.example.wechat-orca-bridge-wecom.plist
launchctl load -w ~/Library/LaunchAgents/com.example.wechat-orca-bridge-feishu.plist
launchctl unload -w ~/Library/LaunchAgents/com.example.wechat-orca-bridge-feishu.plist
```

Note: single-process mode (`run`) already starts all adapters enabled in the config; prefer it to avoid multiple processes competing for `127.0.0.1:8789`.

### Linux (systemd)

The CLI does not generate systemd units; write a user service from the template below (shown for `wecom-run`; substitute `feishu` / `feishu-run` for Feishu, or `run` for single-process). Replace `/opt/wechat-orca-bridge` in `WorkingDirectory` / `ExecStart` with your actual project path; `%h` expands to your home directory:

`~/.config/systemd/user/wechat-orca-bridge-wecom.service`:

```ini
[Unit]
Description=wechat-orca-bridge WeCom intelligent bot adapter
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/wechat-orca-bridge
EnvironmentFile=%h/.config/wechat-orca-bridge/wecom.env
ExecStart=/opt/wechat-orca-bridge/.venv/bin/wechat-orca-bridge wecom-run --config %h/.config/wechat-orca-bridge/config.toml
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
```

```bash
# Put WECOM_SECRET_* (or FEISHU_APP_SECRET_*) in wecom.env with mode 0600
systemctl --user daemon-reload
systemctl --user enable --now wechat-orca-bridge-wecom.service
journalctl --user -u wechat-orca-bridge-wecom.service -f
```

---

## Troubleshooting FAQ

### Not logged in / missing `account.json`

- `status`: `微信登录:   未登录（请先运行 \`uv run wechat-orca-bridge login\`）`
- `run`: `错误：尚未登录微信 iLink Bot，请先运行 \`uv run wechat-orca-bridge login\`。` (exit code 1)
- `send`: `错误：尚未登录微信 iLink Bot，请先运行 \`login\`。` (exit code 1)

Fix: run `uv run wechat-orca-bridge login` again and confirm `~/.config/wechat-orca-bridge/account.json` exists with mode `0600` and contains `bot_token` and `ilink_bot_id`. If login reports `QR login timed out waiting for confirmation.`, complete the scan within 8 minutes; if it reports `QR login stopped after 3 refreshes (expired)` or `(verify_code_blocked)`, re-run `login`; if it reports `Bot is already bound (binded_redirect); no new credentials issued.`, the bot was already bound and no new credentials are issued (use the existing `account.json` or scan a new bot).

### Messages in WeChat get no response / not in the allowlist

- Personal WeChat: the log shows `Dropping unauthorized inbound message from='<id>'`. Check the top-level `allow_from` in `config.toml`:
  - An empty list is fail-closed and rejects everyone; `run` prints `警告：当前 allow_from 为空（fail-closed），所有入站消息都会被拒绝。` on startup.
  - Login only auto-seeds the scanning account's `ilink_user_id` when `allow_from` is empty; if you kept the example placeholder (non-empty), copy `owner=<your ilink_user_id>` from `status` into `allow_from` manually.
- WeCom: the log shows `Dropping unauthorized WeCom message (bot=... from=...)`. Check that bot's `allow_users` (empty = unrestricted; when set, `userid` must match exactly, case-insensitively).
- Feishu: the log shows `Dropping unauthorized Feishu message (bot=... from=...)`. Check that bot's `allow_users` (empty = unrestricted; any of `open_id` / `user_id` / `union_id` matches). Feishu group messages that do not @ the bot are ignored (debug log `Ignoring Feishu group message without bot mention`).
- Proactive push target not in `allow_from`: the CLI prints `发送失败: Recipient '<id>' is not in allow_from`; HTTP `/send` returns `403`.

### Proactive push fails / outside the reply window (`ret=-2`)

- Symptom: CLI `send` prints `发送失败: ... ret=-2 ...`; HTTP `/send` returns `500` with `ret=-2` in the `error`. This means the `context_token` has expired or is invalid.
- Why: iLink is a reply model. Proactive push must carry the `context_token` of that user's latest inbound message (cached in `state.db` under `context_tokens`). After roughly 2 days without a new inbound message from that user, the token may expire. A user who has never messaged the bot has no cached token, and a new conversation cannot be started out of thin air.
- Fix: **send any message to the bot in WeChat** to refresh the `context_token`, then retry `send` / `POST /send`. Use `status` (`Context Token 数`) or the `"used_context_token"` field returned by `send` to check whether a token was attached; for debugging you can also pass `--context-token` / body `context_token` explicitly.
- WeCom: officially the user must first message the bot in that conversation; if the bot is not connected the API returns `503` (`WeCom bot '<name>' is not connected`) — check `wecom_connected_bots` from `GET /health`.
- Feishu: check that `to` / `chat_type` yield the right `receive_id_type`, the app has send permissions, and the bot is in the target chat; failures return `503`.

### HTTP API port already in use

- Only one process can listen on the default `127.0.0.1:8789`. This usually happens when `run` and `wecom-run` / `feishu-run` run at the same time.
- `wecom-run` / `feishu-run` do not exit on a port conflict; they log a warning and continue without the HTTP API: `... HTTP API could not bind 127.0.0.1:8789 (...); continuing without HTTP push. If ... already running, enable [wecom] there instead.`
- `run` fails to start when the port is taken (raises `OSError`, e.g. `[Errno 48] Address already in use` on macOS).
- Fix: keep only one process serving the HTTP API (recommended: enable `[wecom]` / `[feishu]` in a single `run`), add `--no-http` to `wecom-run` / `feishu-run`, change `[http_api].port`, or stop the stale process (for example `lsof -nP -iTCP:8789 -sTCP:LISTEN`).

### Cannot find the `orca` CLI / Orca call failures

- Symptoms: `status --check-orca` prints `Orca 检查:  失败 (...)` (e.g. `[Errno 2] No such file or directory: 'orca'`); WeChat receives `⚠️ [<route>] 调度 Orca 时出错：...`; `@BotName` replies `⚠️ 查询本地 Orca Bot 列表失败（无法解析 @<name>）：...`.
- Fix: make sure `orca` is on `PATH` and `orca bot list --json` succeeds, or set `ORCA_CLI_COMMAND=/path/to/orca`. If running under launchd / systemd, ensure the service `PATH` includes `orca` (the launchd plist copies the generating shell's `PATH`; edit it if needed).
- Bot routes report `Bot '<name>' has no open chats.`: check that `[routes.<name>].bot_name` matches a name from `orca bot list --json`, and that the bot has an open chat in Orca (Home Chat is preferred). After renaming a route or bot, clear cached sessions with `/new <route>`.
- A `worktree` route fails to launch (`Orca command failed (agent launch ...): ...`): check that `worktree_selector` / `repo_path` points to an existing worktree (try `orca worktree list --json`).
- Wait timeout: WeChat receives `⏳ [<route>] 任务仍在 Orca 后台处理中（会话 \`...\`，请求 \`...\`）。...` when a turn exceeds `poll.wait_timeout_sec` (max 600 seconds). The task continues in Orca; inspect it there or ask again in WeChat later. Orca errors reply `⚠️ [<route>] Orca 处理失败：...`.

### `wecom-check` / `feishu-check` errors, or `run` logs that an adapter was disabled

- `wecom-check` / `feishu-check` exit 1 on errors; common messages:
  - `未配置企业微信机器人：请在 config.toml 中添加 [[wecom.bots]]，或设置环境变量 WECOM_BOT_ID 与 WECOM_SECRET`
  - `机器人 '<name>' 缺少 BotID（bot_id / bot_id_env）` / `机器人 '<name>' 缺少 Secret（请设置 secret / secret_env=...）`
  - `未配置飞书机器人：请在 config.toml 中添加 [[feishu.bots]]，或设置环境变量 FEISHU_APP_ID 与 FEISHU_APP_SECRET`
  - `机器人 '<name>' 缺少 App ID（app_id / app_id_env）` / `机器人 '<name>' 缺少 App Secret（请设置 app_secret / app_secret_env=...）`
  - `缺少 websockets 依赖` / `缺少 lark-oapi 依赖` (run `uv sync` again)
- Running `run` with `config.example.toml` as-is leaves `[wecom]` / `[feishu]` enabled with placeholder credentials, so logs show `WeCom adapter disabled for this run: ...` / `Feishu adapter disabled for this run: ...`. For personal WeChat only, set those sections to `enabled = false`; when using an adapter, fill in credentials and verify with `wecom-check` / `feishu-check`.

### iLink returns `-14` (stale-credential cooldown)

When `getupdates` returns `ret`/`errcode` `-14`, the bridge logs `iLink -14 stale token cooldown activated for 1 hour` and enters a 1-hour cooldown during which it does not poll; `status` shows `-14 冷却: 激活中 (until_ms=...)` and `/status` in chat shows `-14 冷却截止(ms)`. Fix: rerun `uv run wechat-orca-bridge login` to refresh credentials; the cooldown also expires automatically after 1 hour.

### Slow replies, chunking, or missing ACK in chat

- Built-in commands do not send ACK. Messages with attachments, `worktree` routes, or normal messages whose route defines `ack_message` receive an ACK before asynchronous processing.
- Replies longer than `text_chunk_limit` (default 2000) are split into multiple messages.
- Duplicate deliveries are deduplicated by `message_id` / `msgid` in `state.db`. If old messages keep arriving, check whether multiple processes share the same account (for WeCom, one BotID supports only one long connection; a new connection kicks the old one).

---

## Tests

```bash
uv run pytest -v
```

The suite uses mock HTTP, WebSocket, protobuf frames, and Orca CLI responses, and never contacts real WeChat, WeCom, Feishu, or Orca services. Coverage includes:

- Protocol parsing and frame building for all three adapters (personal WeChat iLink, WeCom long connection, Feishu long-connection protobuf frames);
- Configuration loading, validation, and credential lookup order (including secret redaction);
- Route precedence, built-in commands, dynamic `@BotName` routing, and prompt construction;
- Media encryption/decryption, CDN upload/download, and attachment persistence;
- Session persistence, deduplication, `-14` cooldown, and multi-turn reuse;
- Feishu reply API behavior (threaded replies, thread-root resolution, `230071`/`230072` fallbacks);
- Proactive push endpoints (`/send`, `/wecom/send`, `/feishu/send` auth and error codes) and CLI behavior.

CI (`.github/workflows/ci.yml`) runs on Ubuntu with Python 3.12 / 3.13 using `uv sync --locked` and `uv run pytest -v`.

---

## License

[MIT](LICENSE) © 2026 Chen Chen
