# wechat-orca-bridge

[English](README.md) | 简体中文

> **免责声明**：本项目为非官方社区项目，与腾讯 / 微信官方无关，也未获其认可或支持。项目基于公开的腾讯 iLink Bot / ClawBot 协议实现，协议变化可能导致功能失效，请自行评估风险并仅用于你有权使用的账号。

基于腾讯官方 **iLink Bot / ClawBot 协议**（与 `@tencent-weixin/openclaw-weixin` 协议完全兼容）的个人微信 ↔ 本地 **Orca** Bot / 项目 Agent 双向路由网桥；同时提供**企业微信智能机器人（API 模式 / 长连接）**与**飞书自建应用机器人（长连接）**适配，可让多个企微 / 飞书机器人分别路由到各自的 Orca bot / 会话。三者共用同一套路由、收件箱与会话存储。

## 架构概览

```mermaid
flowchart LR
    WX["个人微信 (iLink Bot API)"] <-->|"getupdates / sendmessage + CDN AES-128-ECB"| BRIDGE["wechat-orca-bridge"]
    WC["企业微信智能机器人 (长连接 WebSocket)"] <-->|"aibot_msg_callback / aibot_respond_msg / aibot_send_msg"| WECOM["WeCom 适配器 (wecom-run)"]
    FS["飞书自建应用机器人 (长连接 WebSocket)"] <-->|"im.message.receive_v1 / im/v1/messages/:id/reply（话题内回复）/ resources"| FEISHU["Feishu 适配器 (feishu-run)"]
    BRIDGE -->|"内置命令 /help /routes /status /new"| WX
    BRIDGE -->|"default / /assistant /personal / @assistant"| GR["Orca Bot: assistant"]
    BRIDGE -->|"/work / @work"| WK["Orca Bot: work"]
    BRIDGE -->|"/strategy / @strategy"| PS["Orca Worktree: strategy"]
    BRIDGE -->|"@<任意Bot名> (兼容动态查找)"| DYN["Orca Bot: <任意本地 Bot>"]
    WECOM -->|"机器人绑定 orca_bot / route + 发送人 userid 映射"| GR & WK & PS
    FEISHU -->|"机器人绑定 orca_bot / route + 发送人 open_id 映射"| GR & WK & PS
    GR & WK & PS & DYN -->|"HTTP POST 127.0.0.1:8789/send、/wecom/send 或 /feishu/send / CLI send"| BRIDGE
```

## 目录与持久化文件

- **配置目录**（`~/.config/wechat-orca-bridge/`，可通过 `WECHAT_ORCA_CONFIG_DIR` 覆盖）：
  - `account.json`（`0600`）：`bot_token`、`ilink_bot_id`、`ilink_user_id`、`base_url`、`cdn_base_url`
  - `config.toml`（首次运行自动生成，`0600`）：白名单 `allow_from`、`inbox_dir`、本地 HTTP 推送 API 配置、路由表 `routes` 与企微配置 `[wecom]` / `[[wecom.bots]]`、飞书配置 `[feishu]` / `[[feishu.bots]]`
  - 仓库内 `config.example.toml` 提供包含 `[wecom]` 与 `[feishu]` 双机器人示例的完整配置模板
- **数据目录**（`~/.local/share/wechat-orca-bridge/`，可通过 `WECHAT_ORCA_DATA_DIR` 覆盖）：
  - `inbox/YYYY-MM-DD/<msg_id>_<filename>`：自动解密保存的入站图片 / 文件 / 视频 / 语音（个人微信、企微与飞书共用）
  - `state.db`（SQLite WAL）：`get_updates_buf` 游标、入站消息去重（企微去重键 `wecom:<机器人名>:<msgid>`、飞书去重键 `feishu:<机器人名>:<message_id>`）、`-14` 冷却窗口、`context_token` 缓存、`(route_name, user_id) -> orca_session_id` 多轮会话映射（企微会话键为 `wecom:<机器人名>:<userid>`，飞书会话键为 `feishu:<机器人名>:<open_id>`）

## 快速开始

### 1. 安装依赖（使用 `uv`）

```bash
uv sync
```

### 2. 扫码登录绑定微信

```bash
uv run wechat-orca-bridge login
# 如需同时导出二维码图片文件：
uv run wechat-orca-bridge login --qr-out ~/Desktop/ilink-qr.png
```

说明：
- 终端会打印 ASCII 二维码和备用链接；如微信端要求 PIN 验证，按提示输入手机显示的数字即可。
- 登录成功后会以 `0600` 权限保存 `~/.config/wechat-orca-bridge/account.json`。
- 如果 `config.toml` 中 `allow_from` 为空，登录会自动将本次扫码的 `ilink_user_id` 写入白名单（其余未知用户默认 fail-closed 拒绝）。

### 3. 检查状态与路由

```bash
uv run wechat-orca-bridge status --check-orca
uv run wechat-orca-bridge routes
```

### 4. 启动网桥

```bash
uv run wechat-orca-bridge run
# 开启调试日志：
uv run wechat-orca-bridge run -v
```

## 路由与内置命令

### 内置命令（直接响应，不唤醒 LLM）

- `/help`：显示可用内置命令与路由列表
- `/routes`：查看当前路由规则
- `/status`：查看账号、HTTP API、冷却状态与当前缓存的 Orca 会话映射
- `/new [路由名]`：清除指定路由的会话缓存（例如 `/new strategy`），下次消息将开启新对话

### 默认唤醒词与 `@Bot` 路由规则

- **默认消息（无前缀）或 `/assistant`、`/personal`（兼容 `@assistant`）** → `bot:assistant`（默认入口）
- **`/work`（兼容 `@work`）** → `bot:work`（工作项目路由）
- **`/strategy`（兼容 `@strategy`）** → `~/projects/strategy`（自动告知 Agent 附件本地路径，按仓内规范归档调研资料到 `research/competitors/` 并返回精炼分析）
- **`@<任意本地Bot名> <内容>`（兼容语法）** → 动态查询 `orca bot list --json`，若存在同名 Bot 则自动路由并持久化会话 `bot:<name>`；若不存在则直接返回当前可用唤醒词（`/assistant`、`/work`、`/strategy`）与 `@Bot` 提示（不唤醒 LLM）

## 主动推送回微信（CLI 与本地 HTTP API）

任何本地 Orca Bot / 后台 Worker 都可以通过以下两种方式异步把消息或文件推回微信（自动附带最近一次入站消息缓存的 `context_token`）：

### 方式 A：CLI

```bash
uv run wechat-orca-bridge send --to <ilink_user_id> --text "任务已完成"
uv run wechat-orca-bridge send --to <ilink_user_id> --text-file /path/to/summary.md
uv run wechat-orca-bridge send --to <ilink_user_id> --file /path/to/report.png --text "附图"
```

### 方式 B：本地回环 HTTP API（默认 `127.0.0.1:8789`）

Bearer Token 在 `~/.config/wechat-orca-bridge/config.toml` 的 `[http_api].bearer_token` 中查看：

```bash
curl -X POST http://127.0.0.1:8789/send \
  -H "Authorization: Bearer <bearer_token>" \
  -H "Content-Type: application/json" \
  -d '{"to": "<ilink_user_id>", "text": "后台任务执行完毕"}'
```

健康检查：

```bash
curl http://127.0.0.1:8789/health
```

## 企业微信智能机器人（API 模式 / 长连接）

企业微信「智能机器人」支持 **API 模式 → 长连接（WebSocket）**：只需要 `BotID + Secret`，无需公网回调域名，也无需处理回调加解密。一个企微机器人对应一条长连接；多位用户可以各自创建一个机器人、拉进同一个群，通过 `@对应机器人` 或单聊分别路由到各自的 Orca bot / 会话。

参考官方文档：
- 长连接：<https://developer.work.weixin.qq.com/document/path/101463>
- 接收消息：<https://developer.work.weixin.qq.com/document/path/101842>
- WebSocket 地址：`wss://openws.work.weixin.qq.com`

### 1. 在企微管理后台创建智能机器人

1. 登录企业微信管理后台，进入「智能机器人」→ 新建/选择一个智能机器人（建议用户、其他用户各建一个）。
2. 在机器人配置页开启「**API 模式**」，接收消息方式选择「**长连接**」。
3. 保存后获取该机器人的 **BotID** 与 **Secret**（长连接专用密钥，与微信回调模式的 Token/EncodingAESKey 不同）。
4. 注意：**同一个 BotID 同一时间只能保持一条有效长连接**；新连接完成订阅会踢掉旧连接（旧连接会收到 `disconnected_event`）。因此生产环境同一机器人只跑一个进程（需要高可用时用主备，不要双活）。

### 2. 配置

配置与个人微信桥共用 `~/.config/wechat-orca-bridge/config.toml`，可直接参考仓库根目录的 [`config.example.toml`](config.example.toml)。核心片段：

```toml
[wecom]
enabled = true
ws_url = "wss://openws.work.weixin.qq.com"
heartbeat_interval_sec = 30
send_ack = true
ack_message = "已收到，正在处理…"
# 默认复用顶层 inbox_dir，可单独覆盖：
# inbox_dir = "~/.local/share/wechat-orca-bridge/inbox"

# 机器人 1：用户 A -> assistant
[[wecom.bots]]
name = "personal"
bot_id = "WECOM_BOT_ID_1"
secret_env = "WECOM_SECRET_PERSONAL"   # 也可直接写 secret = "..."（不推荐）
orca_bot = "assistant"                    # 绑定任意本地 Orca Bot，或改用 route = "default"
agent = "claude"
mention_names = ["assistant-bot"]           # 群聊 @ 占位名（可多个）
allow_users = []                          # 留空不限制；填写后仅允许这些 userid
welcome_message = "你好，我是assistant。"

[[wecom.bots.user_routes]]                # 同一机器人内按发送人 userid 覆盖默认路由
userid = "USER_TWO_ID"
orca_bot = "work"

# 机器人 2：用户 B -> work
[[wecom.bots]]
name = "work"
bot_id = "WECOM_BOT_ID_2"
secret_env = "WECOM_SECRET_WORK"
orca_bot = "work"
route = "work"
agent = "antigravity"
mention_names = ["work-bot"]
allow_users = ["USER_TWO_ID"]
```

凭证读取优先级：`bot_id` / `secret` 字段 > `bot_id_env` / `secret_env` 指定的环境变量 > `WECOM_BOT_ID_<机器人名大写>` / `WECOM_SECRET_<机器人名大写>` > `WECOM_BOT_ID` / `WECOM_SECRET`。若完全不在 `[wecom]` 中配置机器人，也可以只靠环境变量 `WECOM_BOT_ID` + `WECOM_SECRET`（可加 `WECOM_BOT_NAME`、`WECOM_ORCA_BOT`）启动单机器人。Secret 不会出现在日志、`wecom-check` 输出或对象 `repr` 中。

检查配置（**不会连接真实企业微信**）：

```bash
uv run wechat-orca-bridge wecom-check --config ~/.config/wechat-orca-bridge/config.toml
uv run wechat-orca-bridge wecom-check --json --check-orca
```

### 3. 启动

```bash
# 仅运行企业微信适配器（同时按 config.toml 启动本地 HTTP API，提供 /wecom/send；
# 如果本机已有微信 account.json，也会一并提供原有 /send）
uv run wechat-orca-bridge wecom-run --config ~/.config/wechat-orca-bridge/config.toml
uv run wechat-orca-bridge wecom-run --config ~/.config/wechat-orca-bridge/config.toml -v
```

也可以把 `[wecom] enabled = true` 写进配置后继续用原来的 `uv run wechat-orca-bridge run`：单个进程会同时跑个人微信长轮询 + 企微长连接，并共用 `127.0.0.1:8789` 提供 `/send` 与 `/wecom/send`。**若同时运行 `run` 与 `wecom-run` 两个进程，二者会争用同一个 HTTP 端口**，建议二选一；如仅需企微，用 `wecom-run --no-http` 可关闭本地 HTTP API。

### 4. 拉两个机器人进群 / 单聊 @ 测试

1. 在企业微信里创建一个群，把两个智能机器人都拉进群；或者分别打开与两个机器人的单聊。
2. 单聊直接发消息：`personal` 机器人默认交给绑定的 `orca_bot`（示例为assistant），`work` 机器人按 `orca_bot`/`route` 路由到work；会话按 `wecom:<机器人名>:<userid>` 隔离。
3. 群聊里 `@对应机器人 <内容>`：两个机器人各自收到自己的回调，互不抢答。正文里的 `@机器人` 占位文本会被剥离；`mention_names` 可配置机器人显示名，未配置时会剥离不属于已配置路由 `@Bot名` 的领先 `@token`。
4. 路由优先级：显式 `/assistant`、`/work`、`/strategy` 等前缀或 `@Bot名` > 关键词 > 发送人 `user_routes` 映射 > 机器人 `orca_bot`/`route` 绑定 > 全局默认路由。
5. 支持与个人微信一致的内置命令：`/help`、`/routes`、`/status`、`/new [路由名]`；`/new` 不带参数时清除当前绑定路由下该企微用户的会话缓存。
6. 入站图片/文件/视频会按官方长连接 `url + aeskey`（AES-256-CBC，IV 取 aeskey 前 16 字节，PKCS#7 填充）解密后保存到 `~/.local/share/wechat-orca-bridge/inbox/<日期>/<msgid>_<文件名>` 并附在给 Agent 的提示中；下载或解密失败会优雅降级并直接回复提示。
7. 去重：按 `msgid` 使用 `state.db` 中 `wecom:<机器人名>:<msgid>` 幂等处理；读线程快速下行 ACK（流式消息 `finish=false`）后把耗时工作交给每机器人独立线程池（`max_concurrent_tasks`），同一会话串行、发送按会话限流（`max_sends_per_minute`，文档限制为每会话 30 条/分钟、1000 条/小时）。

### 5. 主动推送（`/wecom/send`）

本地回环 HTTP API 新增 `POST /wecom/send`（Bearer Token 同 `[http_api].bearer_token`），按配置中的机器人名与会话发送 markdown 文本；原有微信 `POST /send` 行为保持不变。

```bash
# 单聊：to/chatid 填 userid，chat_type=1（或 "single"）
curl -X POST http://127.0.0.1:8789/wecom/send \
  -H "Authorization: Bearer <bearer_token>" \
  -H "Content-Type: application/json" \
  -d '{"bot": "personal", "to": "<USERID>", "chat_type": "single", "text": "**后台任务已完成**"}'

# 群聊：chatid 填群回调里的 chatid，chat_type=2（或 "group"）
curl -X POST http://127.0.0.1:8789/wecom/send \
  -H "Authorization: Bearer <bearer_token>" \
  -H "Content-Type: application/json" \
  -d '{"bot": "work", "chatid": "<CHATID>", "chat_type": 2, "text": "日报已生成"}'
```

注意：
- 官方要求用户先在会话中给机器人发过消息，机器人才能主动推送到该会话；单聊 `chatid` 填用户 `userid`，群聊填回调事件中的 `chatid`。
- 主动推送与回复共用频率限制（每会话 30 条/分钟、1000 条/小时），服务端按会话做滑动窗口限流。
- 当前 `/wecom/send` 仅支持文本（markdown）；文件/图片需走 `aibot_upload_media_init/chunk/finish` 分片上传获取 `media_id`，尚未实现，传入 `file_path` 会返回 `400 file_push_not_supported_for_wecom`。
- `/health` 会附带 `wecom_bots` 与 `wecom_connected_bots` 便于探活。

### 6. 常驻运行（macOS launchd / Linux systemd）

**macOS（launchd，与现有个人微信 LaunchAgent 分开或合并均可）**。只跑企微时新建 `~/Library/LaunchAgents/com.example.wechat-orca-bridge-wecom.plist`：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.example.wechat-orca-bridge-wecom</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/you/projects/wechat-orca-bridge/.venv/bin/wechat-orca-bridge</string>
    <string>wecom-run</string>
    <string>--config</string>
    <string>/Users/you/.config/wechat-orca-bridge/config.toml</string>
  </array>
  <key>WorkingDirectory</key><string>/Users/you/projects/wechat-orca-bridge</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/Users/you/.local/share/wechat-orca-bridge/logs/wecom.stdout.log</string>
  <key>StandardErrorPath</key><string>/Users/you/.local/share/wechat-orca-bridge/logs/wecom.stderr.log</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    <!-- 也可把 WECOM_SECRET_* 写在这里，或使用已登录 shell 环境 -->
  </dict>
</dict>
</plist>
```

```bash
mkdir -p ~/.local/share/wechat-orca-bridge/logs
launchctl load -w ~/Library/LaunchAgents/com.example.wechat-orca-bridge-wecom.plist
launchctl unload -w ~/Library/LaunchAgents/com.example.wechat-orca-bridge-wecom.plist
```

如果选择单进程模式（在 `config.toml` 启用 `[wecom]` 后继续用现有 `run` 的 LaunchAgent），无需新增 plist，现有 `uv run wechat-orca-bridge launchd` 保持不变。

**Linux（systemd）**，以 `~/.config/systemd/user/wechat-orca-bridge-wecom.service` 为例：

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
# wecom.env 中放 WECOM_SECRET_*，权限建议 0600
systemctl --user daemon-reload
systemctl --user enable --now wechat-orca-bridge-wecom.service
journalctl --user -u wechat-orca-bridge-wecom -f
```

### 协议实现与仍需真机实测确认的点

长连接协议层已抽象为可测试的 `WeComTransport`（真实实现基于 `websockets`，测试使用 mock transport），严格按官方公开字段实现，没有编造未公开命令。以下细节官方文档未完全公开或在线页面受登录限制，**首次接入真实企微时需实测确认**：

1. **消息 body 结构**：`101842` 接收消息页在未登录企微管理后台时返回空壳。当前按长连接文档示例实现 `text.content`、`image/file/video` 的 `url` + `aeskey`、`mixed.msg_item`、`voice.content`（兼容 `text`），并对 `filename`/`file_name`/`name`、`msg_item`/`items` 做了容错；需实测确认 `file` 是否带文件名字段、`mixed` 子项结构与 `voice` 文本字段名。
2. **`aeskey` 编码与填充**：文档描述 AES-256-CBC、IV 为 key 前 16 字节、PKCS#7 填充至 32 字节倍数，但未明确 `aeskey` 文本是 base64 还是 hex；当前两者都兼容，解密兼容 1..32 字节填充。需实测确认实际返回格式。
3. **回调回执语义**：官方长连接文档未说明 `aibot_msg_callback` 是否需要显式 ACK 帧；当前不编造 ACK 命令，采用「读循环不阻塞 + 立即用同一 `req_id` 发 `aibot_respond_msg` 流式 `finish=false` 的已收到提示 + 异步处理完成后用同一 `stream.id` 发 `finish=true` 最终回复」。若实测发现平台要求回调 ACK，再按实际字段补充。
4. **群聊 @ 占位格式**：官方示例为 `"@RobotA hello robot"`。当前优先按 `mention_names` 剥离，其次在群聊中剥离不属于已配置路由 `@Bot名` 的领先 `@token`；需实测确认占位使用的是机器人显示名还是其他文本。
5. **命令响应与断线**：`aibot_subscribe` / `ping` / `aibot_respond_msg` / `aibot_send_msg` 的响应按 `headers.req_id` 透传关联并记录 `errcode/errmsg`；连接异常按指数退避重连，`disconnected_event` 会触发重连（注意单 Bot 多实例互踢）。需实测心跳 30 秒与服务端超时、重连行为是否匹配线上。
6. **主动推送 `chat_type`**：按文档单聊 `chatid=userid` + `chat_type=1`，群聊 `chatid=回调 chatid` + `chat_type=2`，不传时省略字段由服务端兼容判断；需实测确认单聊/群聊解析。
7. **出站文件/图片/语音/视频**：需要 `aibot_upload_media_init` → `aibot_upload_media_chunk` → `aibot_upload_media_finish` 三步上传换 `media_id`，当前未实现，仅支持文本 markdown 主动推送与流式文本回复。

## 飞书自建应用机器人（长连接）

飞书自建应用机器人使用官方 **WebSocket 长连接** 接收 `im.message.receive_v1` 事件，无需公网回调地址；通过 `App ID + App Secret` 换取 `tenant_access_token` 调用开放平台 API。每台机器人一条独立长连接，多个机器人可在同一进程内并发运行，多位用户可以各自创建一个飞书应用、拉进同一个群，通过 `@对应机器人` 或单聊分别路由到各自的 Orca bot / 会话。

参考官方开放平台文档：<https://open.feishu.cn/document>（开发者后台：<https://open.feishu.cn/app>）。

### 1. 创建企业/团队并邀请家人

1. 在飞书创建（或使用已有）企业/团队（自建应用仅对本企业成员可用）。
2. 在管理后台把多位用户都邀请进同一个企业/团队，确保两人属于同一个 tenant。
3. 飞书桌面端/移动端都能搜到自建机器人并与其单聊、把它拉进群。

### 2. 创建两个自建应用并开启机器人能力

对「assistant」「work」两个机器人各做一遍：

1. 打开 <https://open.feishu.cn/app> → 创建企业自建应用，填写名称（如 `assistant`）、图标等。
2. 进入应用 →「凭证与基础信息」记录 **App ID** 与 **App Secret**（Secret 只保存在环境变量中，不要写入仓库）。
3. 进入「添加应用能力」→ 添加 **机器人**。

### 3. 配置权限（权限管理）

在「权限管理」中开通并申请以下权限（控制台文案可能略有差异，以实际 scope 为准）：

- `im:message`：获取与发送单聊、群组消息
- `im:message:send_as_bot`：以应用身份发送消息（回复与主动推送）
- `im:message.p2p_msg:readonly`：读取用户发给机器人的单聊消息
- `im:message.group_at_msg:readonly`：接收群组中 @ 机器人的消息
- `im:resource`：获取/下载消息中的图片、文件等资源
- 可选：`im:chat:readonly`（读取群信息）、`contact:user.base:readonly`（如需用 user_id 识别发送人）

### 4. 配置事件订阅（长连接）

1. 进入应用 →「事件与回调」→「事件配置」。
2. 订阅方式选择 **使用长连接接收事件**（不要选「将事件发送至开发者服务器」）。
3. 添加事件：**接收消息 v2.0**，事件类型 `im.message.receive_v1`。
4. 保存配置。若控制台提示需要验证长连接，可先在本机执行下方的 `feishu-run` 让客户端连上后再保存（或按控制台提示操作）。

### 5. 发布版本

1. 进入「版本管理与发布」→ 创建版本 → 申请发布（企业自建应用通常需要管理员审核；本人为管理员可直接通过）。
2. 权限或事件订阅变更后，需要重新创建版本并发布才会对线上生效。

### 6. 配置环境变量与 `config.toml`

把两个应用的 App Secret 放到环境变量（推荐写入 `~/.config/wechat-orca-bridge/feishu.env`，权限 `0600`）：

```bash
export FEISHU_APP_SECRET_PERSONAL='<用户 A 的自建应用的 App Secret>'
export FEISHU_APP_SECRET_WORK='<用户 B 的自建应用的 App Secret>'
```

凭证读取优先级（不会在日志/校验输出中打印 Secret 值）：

- App ID：`app_id` 字段 > `app_id_env` 指定变量 > `FEISHU_APP_ID_<BOT名大写>` / `FEISHU_BOT_ID_<BOT名大写>` > `FEISHU_APP_ID` / `FEISHU_BOT_ID`
- App Secret：`app_secret` 字段 > `app_secret_env` 指定变量 > `FEISHU_APP_SECRET_<BOT名大写>` / `FEISHU_SECRET_<BOT名大写>` > `FEISHU_APP_SECRET` / `FEISHU_SECRET`
- 若 `config.toml` 未写 `[feishu]` 且设置了 `FEISHU_APP_ID` + `FEISHU_APP_SECRET`，会自动生成单机器人配置（可用 `FEISHU_BOT_NAME`、`FEISHU_ORCA_BOT`、`FEISHU_MENTION_NAMES` 微调）

`~/.config/wechat-orca-bridge/config.toml` 中追加（完整模板见 `config.example.toml`）：

```toml
[feishu]
enabled = true
base_url = "https://open.feishu.cn"   # 国际版 Lark 用 https://open.larksuite.com
heartbeat_interval_sec = 30
reconnect_base_delay_sec = 2.0
reconnect_max_delay_sec = 60.0
# 默认复用顶层 inbox_dir；如需独立目录可覆盖：
# inbox_dir = "~/.local/share/wechat-orca-bridge/inbox"
send_ack = true
ack_message = "已收到，正在处理…"
text_chunk_limit = 2000              # 长回复自动分段发送
max_concurrent_tasks = 4
max_sends_per_minute = 0             # 0 表示不做本地滑动窗口限流
http_api_enabled = true              # 是否由 feishu-run 进程提供本地 HTTP API（含 /feishu/send）

# 机器人 1：用户 A 的飞书应用，默认路由到 assistant
[[feishu.bots]]
name = "personal"
app_id = "cli_xxxxxxxxxxxxxxxx"      # 用户 A 的自建应用 App ID
app_secret_env = "FEISHU_APP_SECRET_PERSONAL"
orca_bot = "assistant"
agent = "claude"
mention_names = ["assistant-bot"]       # 群里 @ 机器人时的显示名，可配多个
allow_users = []                     # 留空不限制；可填 open_id / user_id / union_id 白名单
ack_message = "已收到，正在转给 assistant 处理…"
welcome_message = "你好，我是assistant，直接发消息即可。"
# 可选：跳过 bot/v3/info 自动解析，直接指定机器人自身 open_id
# bot_open_id = "ou_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"

# 同一机器人内可按发送人 open_id / user_id / union_id 覆盖默认路由
[[feishu.bots.user_routes]]
open_id = "ou_user_two_open_id"
orca_bot = "work"

# 机器人 2：用户 B 的飞书应用，默认路由到 work；也可用 route = "work" 绑定现有路由
[[feishu.bots]]
name = "work"
app_id = "cli_yyyyyyyyyyyyyyyy"      # 用户 B 的自建应用 App ID
app_secret_env = "FEISHU_APP_SECRET_WORK"
orca_bot = "work"
route = "work"
agent = "antigravity"
mention_names = ["work-bot"]
allow_users = ["ou_user_two_open_id"]
welcome_message = "你好，我是work。"

[[feishu.bots.user_routes]]
open_id = "ou_user_one_open_id"
orca_bot = "assistant"
```

字段说明：

- `[[feishu.bots]]` 每个机器人独立长连接、独立 `tenant_access_token`；`name` 用于 `/feishu/send` 的 `bot` 字段与会话隔离。
- `orca_bot` 直接绑定 Orca Bot 名称；也可用 `route` 绑定 `[routes]` 里的静态路由（如 `default`、`work`、`strategy`）。两者都写时 `route` 优先作为路由名。
- `[[feishu.bots.user_routes]]` 支持 `open_id` / `openid` / `userid` / `user_id` / `union_id` 任一标识匹配发送人；优先级：显式 `/assistant` `/work` `/strategy` 等前缀或 `@Bot名` > 发送人 `user_routes` > 机器人默认 `orca_bot` / `route` > 全局默认路由。
- `allow_users` 留空允许所有能触达该应用的成员；填写后按发送人的 `open_id`/`user_id`/`union_id` 任一命中放行，否则静默丢弃。
- `mention_names` 用于识别群聊里 @ 机器人；即使不填，也会用机器人自身 `open_id`（启动时调 `GET /open-apis/bot/v3/info` 获取并缓存，或显式配置 `bot_open_id`）匹配 `mentions[].id`。群聊中未 @ 机器人的消息直接忽略；其他 @ 成员保留为 `@名字`，不会把 `@_user_1` 占位符发给 Agent。
- 入站图片 / 文件 / 语音 / 视频通过 `GET /open-apis/im/v1/messages/{message_id}/resources/{file_key}?type=image|file` 下载到共享 `inbox/YYYY-MM-DD/` 并写入 prompt 的 `[已保存的本地附件]`；下载失败会回复提示而不是让任务静默失败。

### 7. 检查配置与启动

```bash
# 静态检查（不连接真实飞书）：校验机器名、App ID/Secret、路由绑定等
uv run wechat-orca-bridge feishu-check --config ~/.config/wechat-orca-bridge/config.toml
uv run wechat-orca-bridge feishu-check --config ~/.config/wechat-orca-bridge/config.toml --json
uv run wechat-orca-bridge feishu-check --config ~/.config/wechat-orca-bridge/config.toml --check-orca

# 仅运行飞书适配器（同时按 config.toml 启动本地 HTTP API，提供 /feishu/send；
# 如果本机已有微信 account.json，也会一并提供原有 /send）
uv run wechat-orca-bridge feishu-run --config ~/.config/wechat-orca-bridge/config.toml
uv run wechat-orca-bridge feishu-run --config ~/.config/wechat-orca-bridge/config.toml -v
uv run wechat-orca-bridge feishu-run --config ~/.config/wechat-orca-bridge/config.toml --no-http

# 或者与个人微信 / 企微共进程：在 config.toml 启用 [feishu] 后照常执行
uv run wechat-orca-bridge run
```

`run` 会在 `[feishu] enabled = true` 且有启用机器人时自动启动飞书适配器，与个人微信长轮询、企微长连接并发运行、互不阻塞；`feishu-run` 与 `wecom-run` 可以分别独立进程运行，也可与 `run` 合并为单进程（注意 HTTP API 端口只能被一个进程占用）。

### 8. 单聊 / 群聊测试

1. **单聊测试**：在飞书搜索机器人名字（如「assistant」）→ 直接发消息，例如 `查下今天的日程`。应很快收到 ACK（`已收到，正在处理…` 或机器人配置的 `ack_message`），随后收到 Agent 最终回复；`/help`、`/routes`、`/status`、`/new` 由内置命令直接响应，不唤醒 LLM 且不发送 ACK。
2. **群聊测试**：新建群聊，将两个机器人都拉进群（群设置 → 机器人 → 添加机器人）：
   - `@assistant 帮我看下需求` → 路由到 `assistant`；
   - `@work 整理下资料` → 路由到 `work`；
   - 群里不 @ 机器人的普通聊天不会触发机器人；两个机器人同时在一个群里时，飞书只会把 @ 到对应机器人的事件投递给该机器人。
3. **会话隔离**：会话键为 `feishu:<机器人名>:<发送人 open_id>`，不同机器人、不同发送人、不同路由各自维护会话；同一 `message_id` 在 SQLite 中去重（重复投递只处理一次）。
4. **回复链路与话题（thread）**：机器人的 ACK、内置命令回复、最终回复以及长文本分段全部走官方「回复消息」接口 `POST /open-apis/im/v1/messages/:message_id/reply`（不再用 `im/v1/messages` 往群顶层另发消息）。
   - **群聊**：设置 `reply_in_thread: true`，回复目标为触发消息的 `message_id`，ACK 与最终结果（含分段）都回复同一条触发消息，因此落在同一个话题内。
   - **已在话题中的消息**：优先以 `root_id` 作为路径 `message_id` 继续回复在既有话题里（避免又开新话题）；无 `root_id` 时使用 `parent_id`；事件只有 `thread_id` 时先通过 `GET /open-apis/im/v1/messages?container_id_type=thread&container_id=<thread_id>&sort_type=ByCreateTimeAsc&page_size=1` 解析根消息并回复根消息；都无法解析时回退到触发消息。
   - **单聊（p2p）**：同样使用「回复消息」接口回复原消息，但 `reply_in_thread: false`，保持普通单聊回复。
   - **失败降级**：若飞书返回 `230071`（群不支持话题回复）或 `230072`（聚合消息不支持话题回复），记录明确日志后按官方文档改用非话题回复（`reply_in_thread: false`）重试；其他回复接口失败也会记录错误日志并降级为直接向 `chat_id` / `open_id` 发送，避免消息静默丢失。

### 9. 主动推送（`/feishu/send`）

本地回环 HTTP API 新增 `POST /feishu/send`（Bearer Token 同 `[http_api].bearer_token`），原有 `/send` 与 `/wecom/send` 行为保持不变：

```bash
# 单聊：to 填用户 open_id，chat_type=p2p（或 open_id）
curl -X POST http://127.0.0.1:8789/feishu/send \
  -H "Authorization: Bearer <bearer_token>" \
  -H "Content-Type: application/json" \
  -d '{"bot": "personal", "to": "ou_xxxxxxxx", "chat_type": "p2p", "text": "后台任务已完成"}'

# 群聊：to 填群 chat_id，chat_type=group（或 chat_id）
curl -X POST http://127.0.0.1:8789/feishu/send \
  -H "Authorization: Bearer <bearer_token>" \
  -H "Content-Type: application/json" \
  -d '{"bot": "work", "to": "oc_xxxxxxxx", "chat_type": "group", "text": "日报已生成"}'
```

说明：

- `bot` 为 `[[feishu.bots]]` 的 `name`（只有一个启用机器人时可省略）；`to` 也可写成 `open_id` / `chat_id` / `receive_id` 字段。
- `chat_type` 支持 `p2p` / `single` / `open_id` → `receive_id_type=open_id`，`group` / `chat_id` → `chat_id`，`user_id` / `union_id` / `email` 原样透传；省略时以 `oc_` 开头按 `chat_id`，否则按 `open_id`。
- 文本超过 `text_chunk_limit`（默认 2000 字符）时自动分段发送；当前 `/feishu/send` 仅支持文本，传入 `file_path` / `file` 会返回 `400 file_push_not_supported_for_feishu`。
- 未知机器人返回 `404`，参数错误返回 `400`，飞书 API 调用失败返回 `503`；`/health` 会附带 `feishu_bots` 与 `feishu_connected_bots` 便于探活。

### 10. 常驻运行（macOS launchd / Linux systemd）

**macOS（launchd）**：新建 `~/Library/LaunchAgents/com.example.wechat-orca-bridge-feishu.plist`（只跑飞书适配器时）：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.example.wechat-orca-bridge-feishu</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/you/projects/wechat-orca-bridge/.venv/bin/wechat-orca-bridge</string>
    <string>feishu-run</string>
    <string>--config</string>
    <string>/Users/you/.config/wechat-orca-bridge/config.toml</string>
  </array>
  <key>WorkingDirectory</key><string>/Users/you/projects/wechat-orca-bridge</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/Users/you/.local/share/wechat-orca-bridge/logs/feishu.stdout.log</string>
  <key>StandardErrorPath</key><string>/Users/you/.local/share/wechat-orca-bridge/logs/feishu.stderr.log</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    <key>FEISHU_APP_SECRET_PERSONAL</key><string>替换为个人应用 App Secret</string>
    <key>FEISHU_APP_SECRET_WORK</key><string>替换为工作应用 App Secret</string>
  </dict>
</dict>
</plist>
```

```bash
mkdir -p ~/.local/share/wechat-orca-bridge/logs
launchctl load -w ~/Library/LaunchAgents/com.example.wechat-orca-bridge-feishu.plist
launchctl unload -w ~/Library/LaunchAgents/com.example.wechat-orca-bridge-feishu.plist
```

如果选择单进程模式（在 `config.toml` 启用 `[feishu]` 后继续使用现有的 `run` LaunchAgent），无需新增 plist，`launchd` / `launchd --install` 保持不变。

**Linux（systemd）**：`~/.config/systemd/user/wechat-orca-bridge-feishu.service`：

```ini
[Unit]
Description=wechat-orca-bridge Feishu self-built app bot adapter
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/wechat-orca-bridge
EnvironmentFile=%h/.config/wechat-orca-bridge/feishu.env
ExecStart=/opt/wechat-orca-bridge/.venv/bin/wechat-orca-bridge feishu-run --config %h/.config/wechat-orca-bridge/config.toml
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
```

```bash
# feishu.env 中放 FEISHU_APP_SECRET_PERSONAL / FEISHU_APP_SECRET_WORK，权限建议 0600
systemctl --user daemon-reload
systemctl --user enable --now wechat-orca-bridge-feishu.service
journalctl --user -u wechat-orca-bridge-feishu.service -f
```

### 协议实现与真机实测注意点

- 长连接与 REST 调用遵循飞书官方公开接口：`POST /open-apis/auth/v3/tenant_access_token/internal`（`tenant_access_token` 缓存至过期前、失效错误码自动刷新并重试一次）、`GET /open-apis/bot/v3/info`、`POST /open-apis/im/v1/messages?receive_id_type=...`（主动推送/降级发送）、`POST /open-apis/im/v1/messages/{message_id}/reply`（回复原消息，群聊带 `reply_in_thread: true`）、`GET /open-apis/im/v1/messages?container_id_type=thread&container_id={thread_id}`（解析话题根消息）、`GET /open-apis/im/v1/messages/{message_id}/resources/{file_key}?type=...`。
- 长连接端点发现使用 `POST {base_url}/callback/ws/endpoint`，帧为 `lark-oapi` 官方 protobuf `Frame`，事件解析复用官方 `EventDispatcherHandler`；心跳为 `type=ping/pong` 控制帧，事件处理完成后回 `{"code":200}` ACK 帧。官方 SDK 自带 `lark.ws.Client` 使用模块级全局 asyncio loop，无法在同一进程并行多个机器人，因此本适配器按每机器人独立同步 WebSocket 传输层复用其协议类型与事件分发器，多机器人可同时在线；断线按指数退避（默认 2s 起步、上限 60s）重连，成功连接后重置退避。
- 首次接入真实飞书时建议重点确认：
  1. 应用已发布版本且权限生效；事件订阅方式为「使用长连接接收事件」并已添加 `im.message.receive_v1`。
  2. 群聊 @ 机器人的 `mentions[]` 结构与显示名是否匹配 `mention_names`；如显示名不一致，可填写 `bot_open_id` 或保证 `bot/v3/info` 返回的机器人 `open_id` 可正常匹配。
  3. 图片/文件/语音/视频的 `message_type` 与 `content` 字段、`resources` 下载 `type=image|file` 及返回的 `Content-Type` 是否符合预期；群聊中 ACK/最终回复是否通过回复消息接口 + `reply_in_thread: true` 正确落在触发消息的话题内（若群不支持话题回复，确认 `230071` 降级为非话题回复且日志清晰）。
  4. 单聊/群聊中机器人被 @、被拉入群、被移除等事件按平台当前策略投递；`im.message.receive_v1` 中 `chat_type`（`p2p` / `group`）、`sender.sender_type`（忽略 `app` 自身消息）与 `sender_id` 字段。
  5. 消息频率限制、长回复分段（`text_chunk_limit`）与 `tenant_access_token` 过期刷新；如网络需要代理或国际版 Lark，设置 `base_url = "https://open.larksuite.com"` 并确认本机可直连 WS 与 Open API。
  6. 单元测试仅使用 mock HTTP/事件/WebSocket，未连接真实飞书；真实环境不写真实密钥到仓库或 `config.toml`。

## macOS 后台保活（launchd）

生成或直接安装 `LaunchAgent`：

```bash
# 预览 plist 内容
uv run wechat-orca-bridge launchd

# 写入 ~/Library/LaunchAgents/com.example.wechat-orca-bridge.plist
uv run wechat-orca-bridge launchd --install

# 启动与停止
launchctl load -w ~/Library/LaunchAgents/com.example.wechat-orca-bridge.plist
launchctl unload -w ~/Library/LaunchAgents/com.example.wechat-orca-bridge.plist
```

日志路径：`/Users/you/.local/share/wechat-orca-bridge/logs/bridge.stdout.log` 与 `bridge.stderr.log`。

## 测试

```bash
uv run pytest -v
```

包含原有个人微信桥测试，以及企微长连接帧序列化/解析、@ 剥离、幂等去重、多机器人/多发送人路由、流式回复与 `/wecom/send` 主动推送、mock transport 重连/心跳等单元测试；飞书适配测试覆盖事件解析（p2p / group / @ mention 剥离、post 与附件资源、thread 字段）、配置加载与检查、token 缓存与失效刷新、回复消息接口（`/messages/:message_id/reply`、group `reply_in_thread`、已有话题根消息锚定、p2p 普通回复、长文本分段同话题、230071/230072 与通用失败降级）、发送消息 JSON 结构、入站资源下载、多机器人/多发送人与路由优先级、`/feishu/send` 主动推送、mock WebSocket protobuf 分片帧与 ACK、重连退避及 CLI 参数等。
