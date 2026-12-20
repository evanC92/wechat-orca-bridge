# wechat-orca-bridge

[English](README.md) | 简体中文

> **免责声明**：本项目为非官方社区项目，与腾讯 / 微信官方无关，也未获其认可或支持。项目基于公开的腾讯 iLink Bot / ClawBot 协议实现，协议变化可能导致功能失效，请自行评估风险并仅用于你有权使用的账号。

`wechat-orca-bridge` 把**个人微信（iLink Bot / ClawBot 协议）**、**企业微信智能机器人（API 模式 / 长连接）** 和**飞书自建应用机器人（长连接）** 接到本机 **Orca** 的 Bot 与项目工作区会话，支持双向消息路由、附件落盘、会话复用与主动推送。三个适配器共用同一套路由表、收件箱、去重存储和 SQLite 会话映射，可以单独运行，也可以合并在一个进程里运行。

## 目录

- [在微信里连接和使用](#在微信里连接和使用)
- [配置项说明](#配置项说明)
- [架构与数据流](#架构与数据流)
- [特性](#特性)
- [主动推送](#主动推送)
- [企业微信智能机器人](#企业微信智能机器人)
- [飞书自建应用机器人](#飞书自建应用机器人)
- [常驻运行](#常驻运行)
- [排障 FAQ](#排障-faq)
- [测试](#测试)
- [License](#license)

---

## 在微信里连接和使用

这一节按“第一次使用”的顺序，把个人微信从安装到在微信里发第一条消息的完整流程走一遍。

### 1. 前置条件

- **Python ≥ 3.12**（项目用 `uv` 管理虚拟环境和依赖）
- **[uv](https://docs.astral.sh/uv/)**
- **本机可用的 `orca` CLI，且在 `PATH` 中**：网桥通过它列出 Bot、启动工作区会话、发送/等待/读取 Agent 回复。先用 `orca bot list --json` 确认能正常返回；如果 `orca` 不在 `PATH`，可以设置环境变量 `ORCA_CLI_COMMAND=/path/to/orca` 指定可执行文件。
- **手机微信客户端**（用于扫码绑定）
- 可选：本机 Orca 中已有的 Bot（`config.toml` 里 `routes.*.bot_name` 要与 `orca bot list --json` 返回的名字一致）；如果要用 `/strategy` 工作区路由，还需要对应的本地项目目录

### 2. 安装

```bash
git clone https://github.com/evanC92/wechat-orca-bridge.git
cd wechat-orca-bridge
uv sync
```

`uv sync` 会按 `uv.lock` 创建 `.venv` 并安装依赖。下文的命令都使用 `uv run wechat-orca-bridge ...` 在项目目录内运行。

### 3. 准备配置文件

```bash
mkdir -p ~/.config/wechat-orca-bridge
cp config.example.toml ~/.config/wechat-orca-bridge/config.toml
chmod 600 ~/.config/wechat-orca-bridge/config.toml
```

主配置固定读取 `~/.config/wechat-orca-bridge/config.toml`（可用环境变量 `WECHAT_ORCA_CONFIG_DIR` 改配置目录）。仓库根目录的 [`config.example.toml`](config.example.toml) 是带注释的完整模板，逐项字段说明见[配置项说明](#配置项说明)。**第一次使用至少要检查下面这些**：

1. **`allow_from`（个人微信白名单）**
   - 这是唯一允许给机器人发消息的 `ilink_user_id` 列表，**fail-closed**：列表为空时拒绝所有人。
   - **推荐**：复制示例后先把 `allow_from = ["<your-ilink-user-id>"]` 改成 `allow_from = []`，再运行 `login`。登录成功后，网桥会自动把本次扫码账号的 `ilink_user_id` 写入白名单，并打印 `白名单已自动初始化: allow_from = [...]`。
   - 如果保留了示例里的占位符（非空），自动写入**不会**触发；请在登录后把终端打印的 `扫码用户 ID`（或 `status` 里的 `owner=...`）手动填进 `allow_from`。
2. **`routes`（路由与 Orca Bot 名）**
   - `[routes.default].bot_name` 默认是 `assistant`，`[routes.work].bot_name` 默认是 `work`：改成你本机 Orca 的实际 Bot 名；`prefixes` 决定微信里可用的唤醒前缀。
   - `[routes.strategy]` 是工作区（worktree）路由，默认指向 `~/projects/strategy`：把 `worktree_selector`（`path:...`）和 `repo_path` 改成你的实际项目路径；用不到就删掉整段 `[routes.strategy]`。
3. **`[http_api].bearer_token`（主动推送 API 鉴权）**
   - 示例里是占位符 `<replace-with-a-long-random-string>`，**务必换成随机长字符串**（例如用 `openssl rand -hex 24` 生成）。占位符非空，程序不会自动替换它。
4. **`[wecom]` / `[feishu]`（可选适配器）**
   - 示例默认 `enabled = true` 并带占位凭证。只用个人微信时，把这两段改成 `enabled = false`（或直接删除），否则 `run` 启动时会尝试初始化并在日志中提示适配器被禁用。需要时按对应章节填写。
5. 其余保持默认即可：`inbox_dir`、`default_route = "default"`、`[poll]`、`[http_api]` 的 `host`/`port` 等。

> 如果跳过本步骤直接运行 `login`，程序会自动生成一份默认 `config.toml`（`allow_from = []`、含默认 `default`/`work`/`strategy` 三条路由、随机 `bearer_token`，权限 0600）；登录后再按需编辑即可。

### 4. 绑定微信（扫码登录）

```bash
uv run wechat-orca-bridge login

# 终端的二维码不好扫时，顺便导出 PNG（会自动创建父目录）：
uv run wechat-orca-bridge login --qr-out ~/Desktop/ilink-qr.png
```

终端流程：

1. 终端打印 `请使用微信扫描下方二维码完成 iLink Bot 绑定：`、ASCII 二维码和 `备用二维码链接: <二维码内容>`；指定 `--qr-out` 时还会保存 PNG 并打印 `已导出二维码 PNG: <路径>`。
2. 打开手机微信扫描二维码，并按微信端提示完成确认。**如果微信要求 PIN 验证**，终端会提示 `请输入手机微信显示的数字：`——输入手机微信上显示的数字即可；输错会提示 `❌ 数字不匹配，请重新输入手机微信显示的数字：` 并让你重新输入。
3. 轮询期间终端会用 `[iLink] ...` 显示当前状态：
   - `等待扫码...`
   - `已扫码，请在手机微信上确认登录...`
   - `已扫码，正在重定向到目标机房...`（自动切换到服务端返回的机房域名继续轮询）
   - `二维码已过期，正在刷新...` / `PIN 验证失败次数过多，正在刷新二维码...`（最多展示 3 次二维码；仍失败会报 `登录失败: QR login stopped after 3 refreshes (expired)` 或 `(verify_code_blocked)`）
   - `登录已确认！`
   - 登录默认最多等待 480 秒（8 分钟）；超时报 `登录失败: QR login timed out waiting for confirmation.`；如果该机器人已经绑定过，会报 `登录失败: Bot is already bound (binded_redirect); no new credentials issued.`
4. 绑定成功后：
   - 凭证保存到 `~/.config/wechat-orca-bridge/account.json`（权限 `0600`），包含 `bot_token`、`ilink_bot_id`、`ilink_user_id`、`base_url`、`cdn_base_url`。
   - 终端打印 `✅ 微信 iLink Bot 登录成功！`，以及 Bot ID、扫码用户 ID、API Base、凭证路径、配置文件路径和当前白名单。
   - 若 `config.toml` 中 `allow_from` 为空，会自动把本次扫码账号的 `ilink_user_id` 加入白名单；其他用户默认拒绝（fail-closed）。
5. 绑定完成后，在微信里直接给这个机器人会话发消息即可开始使用；建议先做下一步的本机检查，再启动网桥。

### 5. 验证

```bash
uv run wechat-orca-bridge status --check-orca
uv run wechat-orca-bridge routes
```

- `status --check-orca` 打印：配置/数据目录、收件箱目录、`微信登录:   已登录 (bot=..., owner=...)`（未登录会提示先运行 `login`）、白名单、HTTP API 地址、同步游标、`Context Token 数`、活跃路由会话，以及通过 `orca bot list --json` 查到的 `Orca Bots`。加 `--json` 可输出 JSON。
- `routes` 打印每条路由的 `prefixes -> 目标`（`bot:<名字>` 或 `worktree:<selector>`）和已持久化的会话映射；同样支持 `--json`。

### 6. 启动网桥

```bash
uv run wechat-orca-bridge run

# 需要排查问题时开调试日志：
uv run wechat-orca-bridge run -v
```

`run` 会同时做这些事：

- 启动个人微信 iLink 长轮询（`getupdates`）并处理消息；
- 如果 `[wecom]` / `[feishu]` 已启用且有可用机器人，一并在同进程启动对应适配器；
- 如果 `[http_api].enabled = true`，启动 `127.0.0.1:8789` 本地回环推送 HTTP API。

需要后台常驻见[常驻运行](#常驻运行)。

**关于微信 iLink 的收发模式（一定要知道）**：

- iLink Bot 是**长轮询接收 + 答复**模式：`getupdates` 收消息，`sendmessage` 回复，每条出站消息都要带最近一次入站消息的 `context_token`（网桥按用户自动缓存到 `state.db`）。
- 它**不能凭空发起新会话**：只能回复收到过消息的会话。
- 主动推送（CLI `send` / HTTP `/send`）使用的就是该用户最近一次入站消息缓存下来的 `context_token`。**约 2 天**没有收到该用户的新消息后，token 可能过期，此时 `sendmessage` 返回 `ret=-2`（CLI 打印 `发送失败: ...` 并以退出码 1 结束；HTTP `/send` 返回 500 错误 JSON）。处理方式：**先在微信里给机器人发任意一条消息刷新 `context_token`**，再重试推送；也可以用 `--context-token` 手动指定。

### 7. 绑定后在微信里怎么用

#### 直接发消息与路由

绑定后直接在微信里给这个机器人发消息即可，**不需要任何前缀**（默认走 `default` 路由）。默认路由表（`default_routes()`，全部可在 `config.toml` 里覆盖）：

| 微信里发送的内容 | 命中路由 | 目标 |
| --- | --- | --- |
| 无前缀普通消息；`/assistant <内容>`、`/personal <内容>`、`@assistant <内容>` | `default`（`bot`） | Orca Bot `assistant`（`routes.default.bot_name`） |
| `/work <内容>`、`@work <内容>` | `work`（`bot`） | Orca Bot `work`（`routes.work.bot_name`） |
| `/strategy <内容>`、`@strategy <内容>` | `strategy`（`worktree`） | 工作区 `~/projects/strategy`（`routes.strategy.worktree_selector`，agent `claude`） |
| `@<任意本地 Orca Bot 名> <内容>` | 动态路由 `bot:<名字>` | 通过 `orca bot list --json` 找到的同名 Bot |
| 未知的 `@<名字> <内容>` | — | 不唤醒 LLM，直接回复可用唤醒词提示 |

路由细节：

- **前缀语法**：不区分大小写；前缀后面必须是空白、`:` / `：` 或消息结束。例如 `/work 帮我看下`、`/work：帮我看下`、单独发送 `/strategy` 都可以；`/strategyxyz` 这类非边界前缀不会命中，会回退到默认路由。静态前缀按最长优先匹配。
- **解析顺序**（个人微信 `resolve_inbound_route`）：静态前缀（路由 `prefixes` 里的 `/...` 与 `@...`）→ 领先的 `@Bot名`（先匹配路由的 `bot_name`，未命中再动态查询 `orca bot list --json`）→ 路由 `keywords` 关键词 → 默认路由。
- **动态 `@Bot名`**：匹配不区分大小写；找不到时直接回复类似 `未找到名为 @<名字> 的 Bot。... 常用唤醒词：/assistant、/work、/strategy（也支持 @Bot名）；不加前缀默认由 assistant 处理；发送 /routes 查看完整列表。`，不会唤醒 LLM。若查询 `orca bot list` 失败，会回复 `⚠️ 查询本地 Orca Bot 列表失败（无法解析 @<名字>）：...`。
- **`bot` 路由的执行**：首次使用会调用 `orca bot chats --bot <bot_name> --json` 选该 Bot 的会话（优先 `home: true` 且 `homeOf` 为空或 `owner` 的 Home Chat，否则第一个未关闭会话）并缓存；之后同一 `(路由, 用户)` 复用缓存。Bot 没有打开中的会话时报 `Bot '<name>' has no open chats.`。
- **`worktree` 路由的执行**：首次使用调用 `orca agent launch --agent <agent> --worktree <worktree_selector> --surface chat --json` 新开工作区对话并缓存；后续轮次复用同一会话。
- **会话隔离**：`(路由名, 用户)` 映射保存在 `state.db`；企业微信 / 飞书会话键分别为 `wecom:<机器人名>:<userid>`、`feishu:<机器人名>:<open_id>`，不同机器人、不同发送人互不串话。
- 每次回复通过 `orca agent send` 发送提示词、`orca agent wait` 等待、`orca agent read` 读取本轮最新助手回复（`[poll].wait_timeout_sec` 内未完成会回复“⏳ 任务仍在 Orca 后台处理中”）。

#### 内置命令（不唤醒 LLM）

带 `/` 的以下命令由网桥直接回复，不经过 Orca；带附件的消息不会触发内置命令（会按普通消息路由）。企业微信 / 飞书同样支持，`/new` 不带参数时重置当前机器人绑定路由的会话。

| 命令 | 作用 |
| --- | --- |
| `/help` | 显示内置命令、快捷唤醒前缀、已配置路由与当前本地 Orca Bots |
| `/routes` | 显示当前路由规则（前缀、关键词、目标）与本地 Orca Bots |
| `/status` | 显示 Bot ID、当前用户、收件箱目录、HTTP 推送 API、`-14` 冷却状态与当前用户的活跃 Orca 会话映射 |
| `/new [路由名]` | 清除指定路由的会话缓存；省略参数重置 `default`（企微/飞书为当前绑定路由）。如 `/new strategy`、`/new work`、`/new <Bot名>`；找不到路由时回复 `未找到路由 '<名字>'。可用路由：...` |

#### 群聊怎么用

- **个人微信（iLink）**：该适配器按一对一（用户 ↔ 机器人）会话处理消息（协议字段只有 `from_user_id` / `to_user_id`），没有群聊逻辑；适合直接与自己的机器人对话。
- **企业微信 / 飞书**：支持把机器人拉进群，在群里 @ 对应机器人发送消息；正文里可以用 `/assistant`、`/work`、`/strategy` 等前缀切换路由。群消息里的 `@机器人` 占位文本会被剥离；飞书群聊里未 @ 机器人的消息会被直接忽略；具体行为见各自章节。

#### 附件能力

- **个人微信入站**：支持图片、文件、视频、语音。媒体按 iLink CDN 的 AES-128-ECB 解密后保存到 `inbox/YYYY-MM-DD/<msg_id>_<文件名>`（文件名会做安全清理，重名自动加后缀）。引用/回复消息的上下文（`ref_msg` 标题与文本）会以 `[引用消息上下文]` 注入提示词；语音会保存 `.silk` 文件，平台带转写文本时还会以 `[语音转文字]` 注入。附件本地路径以 `[已解密保存的本地附件]` 段附在给 Agent 的提示词中；下载失败的附件会被跳过并记录警告日志。
- **个人微信出站**：文本回复超过 `[poll].text_chunk_limit`（默认 2000 字符）会自动分段发送。主动推送的 `--file` / `/send` 的 `file_path` 支持图片（`.png`、`.jpg`、`.jpeg`、`.gif`、`.webp`、`.bmp`）、视频（`.mp4`、`.mov`、`.m4v`、`.webm`、`.avi`）和其它文件；会先加密上传 CDN，再以对应媒体类型发送；同时提供 `text` 时会先发一条文本说明再发文件。没有暴露语音条目的主动推送。
- **企业微信入站**：支持文本、语音（转写文本）、混合消息（mixed）、图片、文件、视频；媒体按官方长连接的 `url + aeskey`（AES-256-CBC）解密保存到 `inbox/YYYY-MM-DD/`。下载或解密失败会回复 `⚠️ 附件下载失败，暂时无法读取该附件：...`；不支持的消息类型或空消息会回复 `已收到（消息类型: <类型>），但暂不支持该类型或内容为空。`。出站支持文本/markdown 流式回复；主动推送仅文本。
- **飞书入站**：支持文本、富文本（post，含链接/图片/媒体）、图片、文件、音频、视频（media）、表情贴纸；通过开放平台资源接口下载到 `inbox/YYYY-MM-DD/` 并以 `[已保存的本地附件]` 注入提示词；下载失败会回复警告提示。出站支持文本回复（自动分段）；主动推送仅文本。
- 附件不是只把云端链接交给 Agent，而是下载解密成本地真实文件，提示词中给出本地绝对路径，Agent 直接读取即可。

#### 谁能用（白名单与安全）

- **个人微信**：顶层 `allow_from`。默认 fail-closed：不在名单中的发送者消息直接丢弃（日志 `Dropping unauthorized inbound message from='<id>'`，不回复）；`allow_from` 为空时拒绝所有人（`run` 启动会打印警告）。主动推送的 `to` 目标也必须在 `allow_from` 内，否则报错 / HTTP 403。
- **企业微信 / 飞书**：每个 `[[wecom.bots]]` / `[[feishu.bots]]` 各自有 `allow_users`。与个人微信相反，**`allow_users` 留空表示不限制**；填写后企业微信按 `userid`（大小写不敏感）匹配，飞书按发送人的 `open_id` / `user_id` / `union_id` 任一匹配，否则丢弃并记日志。
- 密钥建议放环境变量（`secret_env` / `app_secret_env`），不要写进配置文件；`config.toml` 与 `account.json` 保持 `0600` 权限。

```text
微信消息
   │
   ▼
wechat-orca-bridge ── allow_from 白名单 → 缓存 context_token → 解密保存附件 → 去重
   │
   ├─ 内置命令（/help /routes /status /new）→ 直接回复，不唤醒 LLM
   │
   └─ 路由解析（前缀 > @Bot名 > 关键词 > 默认）
          ├─ bot 路由 ──► Orca Bot 会话（orca bot chats / agent send / wait / read）
          └─ worktree 路由 ──► 工作区会话（orca agent launch → agent send / wait / read）
                 │
                 ▼
          回复按 context_token 发回微信（长文本自动分段）
```

---

## 配置项说明

配置文件：`~/.config/wechat-orca-bridge/config.toml`（`0600`）。目录可用 `WECHAT_ORCA_CONFIG_DIR` 覆盖。`config.toml` 不存在时，大多数命令（`login` / `status` / `routes` / `run` 等）会自动生成默认配置并保存（`bearer_token` 缺失时自动生成随机值）。完整带注释模板见 [`config.example.toml`](config.example.toml)。

### 顶层与核心配置

| 配置项 | 默认值 / 示例 | 说明 |
| --- | --- | --- |
| `allow_from` | `[]` | 个人微信白名单（`ilink_user_id` 列表）。fail-closed：空列表拒绝所有入站消息与主动推送目标 |
| `inbox_dir` | `~/.local/share/wechat-orca-bridge/inbox` | 入站附件保存目录（`~` 会展开） |
| `default_route` | `"default"` | 无匹配时使用的路由名 |
| `route_tag` | 未设置 | 可选；设置后 iLink 请求附加 `SKRouteTag` 请求头与 `_cradle_hostname` 查询参数（一般无需设置） |
| `[http_api].enabled` | `true` | 是否启动本地回环 HTTP 推送 API |
| `[http_api].host` | `"127.0.0.1"` | 监听地址（默认仅本机回环） |
| `[http_api].port` | `8789` | 监听端口；同一时间只能被一个进程占用 |
| `[http_api].bearer_token` | 缺失时自动生成随机值 | `POST /send`、`/wecom/send`、`/feishu/send` 需要 `Authorization: Bearer <token>`；示例文件里的占位符非空，**复制后必须手动替换** |
| `[poll].long_poll_timeout_ms` | `35000` | `getupdates` 长轮询超时；若服务端返回 `longpolling_timeout_ms`，运行时会采用新值 |
| `[poll].wait_timeout_sec` | `600`（范围 1–600） | `orca agent wait` 等待上限；超时会回复“任务仍在 Orca 后台处理中” |
| `[poll].text_chunk_limit` | `2000`（最小 200） | 微信长文本回复的分段长度 |
| `[poll].send_ack` | `true` | 是否先发送收到回执；路由配置了 `ack_message`（默认路由都有）、或带附件、或 `worktree` 路由时会先回 ACK（内置命令不发 ACK） |

### `[routes.<路由名>]`

配置里写了 `routes` 就按配置加载；`routes` 为空时使用代码内置的 `default_routes()`（`default`、`work`、`strategy` 三条）。

| 字段 | 默认值 / 示例 | 说明 |
| --- | --- | --- |
| `target_type` | 示例为 `"bot"` / `"worktree"`（缺省按 `"bot"`） | 路由目标类型 |
| `prefixes` | `["/assistant", "/personal", "@assistant"]` | 唤醒前缀（可同时含 `/...` 与 `@...`）；不区分大小写，按最长前缀优先匹配 |
| `keywords` | `[]` | 消息包含任一关键词（不区分大小写）即命中，优先级低于前缀与 `@Bot名` |
| `bot_name` | `"assistant"` | `target_type = "bot"` 必填：本地 Orca Bot 名称 |
| `session_id` | 未设置 | 可选：固定 Orca 会话 ID（`orca_session_id:` 前缀可省略），跳过自动查找会话 |
| `worktree_selector` | `"path:~/projects/strategy"` | `target_type = "worktree"` 使用，传给 `orca agent launch --worktree`；缺省回退为 `path:<repo_path>` |
| `repo_path` | `"~/projects/strategy"` | 可选：项目路径（原样使用；也用于 `strategy` 路由提示词中的归档目录提示） |
| `agent` | `"claude"` | `worktree` 路由启动时传给 `--agent` 的 Agent 名 |
| `ack_message` | 如 `"已收到，正在转给 assistant 处理…"` | 收到消息后的即时回执文本（`send_ack = false` 时不发） |
| `description` | 如 `"默认路由到 assistant（默认入口）"` | 在 `/help`、`/routes` 和提示词头部展示 |
| `system_hint` | 未设置 | 可选：以 `[附加指令]` 形式追加到发给 Agent 的提示词末尾 |

企业微信（`[wecom]` / `[[wecom.bots]]`）与飞书（`[feishu]` / `[[feishu.bots]]`）的配置字段分别在对应章节的配置示例和说明中列出；它们的完整示例也在 [`config.example.toml`](config.example.toml) 中。

常用环境变量：

| 环境变量 | 作用 |
| --- | --- |
| `WECHAT_ORCA_CONFIG_DIR` | 覆盖配置目录（默认 `~/.config/wechat-orca-bridge`） |
| `WECHAT_ORCA_DATA_DIR` | 覆盖数据目录（默认 `~/.local/share/wechat-orca-bridge`） |
| `ORCA_CLI_COMMAND` | 指定 `orca` 可执行文件路径/命令（默认 `orca`） |

---

## 架构与数据流

```mermaid
flowchart LR
    WX["个人微信 (iLink Bot API)"] <-->|"getupdates / sendmessage + CDN AES-128-ECB"| BRIDGE["wechat-orca-bridge"]
    WC["企业微信智能机器人 (长连接 WebSocket)"] <-->|"aibot_msg_callback / aibot_respond_msg / aibot_send_msg"| WECOM["WeCom 适配器 (wecom-run)"]
    FS["飞书自建应用机器人 (长连接 WebSocket)"] <-->|"im.message.receive_v1 / im/v1/messages/:id/reply（话题内回复）/ resources"| FEISHU["Feishu 适配器 (feishu-run)"]
    BRIDGE -->|"内置命令 /help /routes /status /new"| WX
    BRIDGE -->|"default / /assistant /personal / @assistant"| GR["Orca Bot: assistant"]
    BRIDGE -->|"/work / @work"| WK["Orca Bot: work"]
    BRIDGE -->|"/strategy / @strategy"| PS["Orca Worktree: strategy"]
    BRIDGE -->|"@<任意Bot名> (动态查找)"| DYN["Orca Bot: <任意本地 Bot>"]
    WECOM -->|"机器人绑定 orca_bot / route + 发送人 userid 映射"| GR & WK & PS
    FEISHU -->|"机器人绑定 orca_bot / route + 发送人 open_id 映射"| GR & WK & PS
    GR & WK & PS & DYN -->|"HTTP POST 127.0.0.1:8789/send、/wecom/send 或 /feishu/send / CLI send"| BRIDGE
```

```text
个人微信 / 企业微信 / 飞书
        │  入站消息 + 附件
        ▼
  wechat-orca-bridge ──► 静态前缀 / @Bot名 / 关键词 / user_routes / 机器人绑定 / 默认路由
        │                       │
        │                       ▼
        │                 Orca 会话（bot 的 Home/打开会话，或 worktree 新对话；
        │                 按 (路由, 用户) 持久化在 state.db）
        │                       │
        ▼                       │  CLI send 或本地回环 HTTP API
  inbox/YYYY-MM-DD/             ▼
  state.db (SQLite)      ◄── 回复发回原聊天
```

### 目录与持久化文件

- **配置目录**（默认 `~/.config/wechat-orca-bridge/`，由 `WECHAT_ORCA_CONFIG_DIR` 覆盖）：
  - `account.json`（`0600`）：个人微信登录凭证 `bot_token`、`ilink_bot_id`、`ilink_user_id`、`base_url`、`cdn_base_url`
  - `config.toml`（`0600`，缺失时自动生成，或从 `config.example.toml` 复制）：白名单、路由、HTTP API、`[wecom]`、`[feishu]`
- **数据目录**（默认 `~/.local/share/wechat-orca-bridge/`，由 `WECHAT_ORCA_DATA_DIR` 覆盖）：
  - `inbox/YYYY-MM-DD/<msg_id>_<filename>`：解密保存的入站图片 / 文件 / 视频 / 语音（三个适配器共用，除非适配器单独配置了 `inbox_dir`）
  - `state.db`（SQLite WAL）：
    - `kv_state`：`get_updates_buf` 长轮询游标、`-14` 冷却截止时间
    - `processed_messages`：消息去重（个人微信 `msg:<message_id>`；企微 `wecom:<机器人名>:<msgid>`；飞书 `feishu:<机器人名>:<message_id>`）
    - `context_tokens`：每个用户的最近一次 `context_token` 与更新时间
    - `route_sessions`：`(route_name, wechat_user_id) -> orca_session_id` 多轮会话映射
  - `logs/`：`launchd --install` 生成的桥日志目录（`bridge.stdout.log` / `bridge.stderr.log`）

### 与 Orca CLI 的交互

网桥通过子进程调用 `orca` CLI（命令名可用 `ORCA_CLI_COMMAND` 覆盖），主要用到的命令：

| 命令 | 用途 |
| --- | --- |
| `orca bot list --json` | `/help`、`/routes`、`@Bot名` 动态路由、`status --check-orca` 与 `wecom-check`/`feishu-check --check-orca` |
| `orca bot chats --bot <name> --json` | 为 `bot` 路由找该 Bot 的 Home Chat / 打开中的会话 |
| `orca agent launch --agent <agent> --worktree <selector> --surface chat --json` | 为 `worktree` 路由启动新的聊天会话 |
| `orca agent send <session_id> <prompt> --json` | 把构造好的提示词发给会话，返回 `requestId` |
| `orca agent wait <request_id> --timeout <sec> --json` | 等待本轮完成（超时上限 600 秒） |
| `orca agent read <session_id> --limit 50 --json` | 读取会话条目，提取本轮最新助手回复 |

如果缓存的会话失效/被关闭，`run_turn` 会清除缓存并重新解析（或重新 launch）一次后再发送。

---

## 特性

- **个人微信适配器（iLink Bot / ClawBot）**：`getupdates` 长轮询、二维码登录（含机房重定向与 PIN 验证）、文本自动分段、CDN AES-128-ECB 媒体传输（入站支持图片/文件/视频/语音，出站主动推送支持图片/视频/文件）、引用与语音转写提取。
- **企业微信智能机器人适配器（API 模式 / 长连接）**：用 `BotID + Secret` 订阅 WebSocket，流式 ACK 与最终回复，剥离群聊 `@` 占位，AES-256-CBC 解密媒体，按 `msgid` 去重，按会话限流。
- **飞书自建应用机器人适配器（长连接）**：通过官方长连接接收 `im.message.receive_v1`，使用 `POST /open-apis/im/v1/messages/:message_id/reply` 回复原消息（群聊 `reply_in_thread: true` 保持在触发消息话题内），处理 `230071` / `230072` 降级，下载消息资源，缓存 `tenant_access_token`。
- **统一路由**：静态前缀、`@Bot名` 动态查询、关键词、发送人 `user_routes`、机器人 `orca_bot` / `route` 绑定和全局默认路由，优先级明确。
- **持久会话**：每个 `(路由, 用户)` 复用同一个 Orca 会话；`/new [路由名]` 清除缓存；企业微信/飞书会话按机器人和平台隔离。
- **内置命令**：`/help`、`/routes`、`/status`、`/new` 直接响应，不唤醒 LLM。
- **附件落盘**：入站图片、文件、视频、音频保存到 `inbox/YYYY-MM-DD/<msg_id>_<filename>`，提示词自动附带本地路径。
- **主动推送**：任何本地 Agent 都可以通过 CLI 或带 Bearer Token 的回环 HTTP API 把文本/文件推回聊天。
- **多机器人、多用户**：一个进程内可并发运行多个企业微信/飞书机器人，凭证与会话互相隔离。
- **密钥卫生**：优先从环境变量读取密钥，`repr`、日志和检查命令都会脱敏，配置流程不会把密钥写进文件。

---

## 主动推送

任何本地 Orca Bot / 后台任务都可以通过 CLI 或本地回环 HTTP API 主动把消息或文件推回个人微信（以及通过各自接口推送到企业微信、飞书）。

### 方式 A：CLI `send`（微信）

```bash
uv run wechat-orca-bridge send --to <ilink_user_id> --text "任务已完成"
uv run wechat-orca-bridge send --to <ilink_user_id> --text-file /path/to/summary.md
uv run wechat-orca-bridge send --to <ilink_user_id> --file /path/to/report.png --text "附图"
uv run wechat-orca-bridge send --text "只有一个 allow_from 用户时可省略 --to"
uv run wechat-orca-bridge send --to <ilink_user_id> --text "重试" --context-token <context_token>
```

- 参数：`--to`（目标 `ilink_user_id`；`allow_from` 恰好只有一个用户时可省略）、`--text`、`--text-file`（读取 UTF-8 文件内容，给出时覆盖 `--text`）、`--file`（可选，本地图片/视频/文件，发送前会先发 `--text` 作为说明）、`--context-token`（覆盖默认缓存值）。
- 必须已登录（存在 `account.json`）且目标在 `allow_from` 内。
- 成功时向 stdout 输出 JSON：`{"ok": true, "to": "<id>", "sent_count": <消息条数>, "used_context_token": <bool>}`。
- 失败时向 stderr 输出 `发送失败: <原因>` 并返回退出码 1；未登录会提示 `错误：尚未登录微信 iLink Bot，请先运行 \`login\`。`。

### 方式 B：本地回环 HTTP API

在 `[http_api] enabled = true` 时由 `run`（或 `wecom-run` / `feishu-run`）启动，默认监听 `127.0.0.1:8789`。`POST` 接口都需要请求头 `Authorization: Bearer <bearer_token>`（token 见 `config.toml` 的 `[http_api].bearer_token`）；`GET /health` 不需要鉴权。

| 接口 | 请求体 | 说明 |
| --- | --- | --- |
| `GET /health` | — | 返回 `{"ok": true, "bot_id": ..., "allow_from_count": N}`；若对应适配器运行中，还会附带 `wecom_bots` / `wecom_connected_bots`、`feishu_bots` / `feishu_connected_bots` |
| `POST /send` | `{"to": "<ilink_user_id>", "text": "...", "file_path": "/path/to/file", "context_token": "..."}` | 发给个人微信；`to` 省略且 `allow_from` 只有一个用户时用该用户；`text` 与 `file_path` 至少一个；返回 `{"ok": true, "to": ..., "sent_count": N, "used_context_token": bool}` |
| `POST /wecom/send` | `{"bot": "personal", "chatid": "<userid或chatid>", "chat_type": "single" 或 "group"（或 1/2）, "text": "markdown"}` | 发到企业微信会话；`chatid` 也可写 `chat_id`/`to`；`bot` 也可写 `bot_name`，只有一个启用机器人时可省略；仅文本/markdown |
| `POST /feishu/send` | `{"bot": "personal", "to": "<open_id或chat_id>", "chat_type": "p2p" 或 "group", "text": "..."}` | 发到飞书会话；`to` 也可写 `open_id`/`chat_id`/`receive_id`；`chat_type` 决定 `receive_id_type`（`p2p`/`single`/`open_id` → `open_id`；`group`/`chat_id` → `chat_id`；`user_id`/`union_id`/`email` 原样透传；省略时 `oc_` 开头按 `chat_id`，否则按 `open_id`）；仅文本 |

```bash
# 健康检查
curl http://127.0.0.1:8789/health

# 推送到个人微信
curl -X POST http://127.0.0.1:8789/send \
  -H "Authorization: Bearer <bearer_token>" \
  -H "Content-Type: application/json" \
  -d '{"to": "<ilink_user_id>", "text": "后台任务执行完毕"}'

# 推送到企业微信（单聊；群聊把 chatid 换成群回调里的 chatid，chat_type 用 group / 2）
curl -X POST http://127.0.0.1:8789/wecom/send \
  -H "Authorization: Bearer <bearer_token>" \
  -H "Content-Type: application/json" \
  -d '{"bot": "personal", "chatid": "<USERID>", "chat_type": "single", "text": "**后台任务已完成**"}'

# 推送到飞书（单聊；群聊把 to 换成群 chat_id，chat_type 用 group）
curl -X POST http://127.0.0.1:8789/feishu/send \
  -H "Authorization: Bearer <bearer_token>" \
  -H "Content-Type: application/json" \
  -d '{"bot": "personal", "to": "ou_xxxxxxxx", "chat_type": "p2p", "text": "后台任务已完成"}'
```

返回与错误码（JSON 形如 `{"ok": false, "error": "..."}`）：

- 鉴权失败：`401 {"error": "unauthorized"}`（`Authorization` 缺失/错误或 `bearer_token` 为空）。
- 请求体不是合法 JSON 对象：`400 invalid_json` / `json_body_must_be_object` / `invalid_content_length`。
- `/send`：目标不在 `allow_from` → `403`（`Recipient '...' is not in allow_from`）；文件不存在或参数缺失 → `400`；未配置微信（如没有 `account.json` 的 `wecom-run`/`feishu-run`）→ `503 wechat_not_configured`；其他异常 → `500`。
- `/wecom/send` 与 `/feishu/send`：传入 `file_path` / `file` → `400 file_push_not_supported_for_wecom` / `file_push_not_supported_for_feishu`；未知机器人 → `404`；机器人未连接/发送失败 → `503`；参数错误 → `400`；适配器未运行（接口未注册）→ `404 not_found`。
- 未知路径 → `404 not_found`。

说明：

- 个人微信 `/send` 与 CLI `send` 使用 `state.db` 中该用户最近一次入站消息缓存的 `context_token`；约 2 天没有新入站消息后 token 可能过期并返回 `ret=-2`，此时先在微信里给机器人发任意一条消息刷新再重试（也可显式传 `context_token`）。
- 企业微信官方要求用户先在会话中给机器人发过消息，机器人才能向该会话主动推送；单聊 `chatid` 填用户 `userid`，群聊填回调事件里的 `chatid`。主动推送与回复共用每会话限流（`max_sends_per_minute`，默认 25；官方文档限制为每会话 30 条/分钟、1000 条/小时）。
- `/send` 支持 `file_path`；`/wecom/send`、`/feishu/send` 目前仅支持文本。
- 给 `bot` 路由的提示词里会自动附带推送方式（本地 HTTP API 或 `wechat-orca-bridge send`），Agent 可以直接调用。

---

## 企业微信智能机器人

企业微信「智能机器人」支持 **API 模式 → 长连接（WebSocket）**：只需要 `BotID + Secret`，无需公网回调域名，也无需处理回调加解密。一个企微机器人对应一条长连接；多位成员可以各自创建一个机器人、拉进同一个群，通过 `@对应机器人` 或单聊分别路由到各自的 Orca Bot / 会话。

参考官方文档：

- 长连接：<https://developer.work.weixin.qq.com/document/path/101463>
- 接收消息：<https://developer.work.weixin.qq.com/document/path/101842>
- WebSocket 地址：`wss://openws.work.weixin.qq.com`

### 1. 在企微管理后台创建智能机器人

1. 登录企业微信管理后台，进入「智能机器人」→ 新建/选择一个智能机器人（多位成员可各建一个）。
2. 在机器人配置页开启「**API 模式**」，接收消息方式选择「**长连接**」。
3. 保存后获取该机器人的 **BotID** 与 **Secret**（长连接专用密钥，与回调模式的 Token/EncodingAESKey 不同）。
4. 注意：**同一个 BotID 同一时间只能保持一条有效长连接**；新连接完成订阅会踢掉旧连接（旧连接会收到 `disconnected_event`）。生产环境同一机器人只跑一个进程（需要高可用时用主备，不要双活）。

### 2. 配置

配置与个人微信桥共用 `~/.config/wechat-orca-bridge/config.toml`，完整模板见 [`config.example.toml`](config.example.toml)。核心片段：

```toml
[wecom]
enabled = true
ws_url = "wss://openws.work.weixin.qq.com"
heartbeat_interval_sec = 30
reconnect_base_delay_sec = 2.0
reconnect_max_delay_sec = 60.0
# 默认复用顶层 inbox_dir，可单独覆盖：
# inbox_dir = "~/.local/share/wechat-orca-bridge/inbox"
send_ack = true
ack_message = "已收到，正在处理…"
max_concurrent_tasks = 4
max_sends_per_minute = 25
http_api_enabled = true

# 机器人 1：用户 A -> assistant
[[wecom.bots]]
name = "personal"
bot_id = "YOUR_WECOM_BOT_ID_1"
secret_env = "WECOM_SECRET_PERSONAL"   # 也可直接写 secret = "..."（不推荐）
orca_bot = "assistant"                  # 绑定任意本地 Orca Bot，或改用 route = "default"
agent = "claude"
mention_names = ["assistant-bot"]       # 群聊 @ 占位名（可配多个）
allow_users = []                        # 留空不限制；填写后仅允许这些 userid
ack_message = "已收到，正在转给 assistant 处理…"
welcome_message = "你好，我是 assistant，直接发消息即可。"

# 同一机器人内按发送人 userid 覆盖默认路由（可写 orca_bot 或 route）
[[wecom.bots.user_routes]]
userid = "USER_TWO_ID"
orca_bot = "work"

# 机器人 2：用户 B -> work
[[wecom.bots]]
name = "work"
bot_id = "YOUR_WECOM_BOT_ID_2"
secret_env = "WECOM_SECRET_WORK"
orca_bot = "work"
route = "work"
agent = "antigravity"
mention_names = ["work-bot"]
allow_users = ["USER_TWO_ID"]
welcome_message = "你好，我是 work 助理。"

[[wecom.bots.user_routes]]
userid = "USER_ONE_ID"
orca_bot = "assistant"
```

字段说明：

- 顶层 `[wecom]`：`enabled`（默认有机器人时 true）、`ws_url`、`heartbeat_interval_sec`（默认 30）、`reconnect_base_delay_sec` / `reconnect_max_delay_sec`（默认 2 / 60）、`connect_timeout_sec`（默认 10）、`recv_timeout_sec`（默认 1）、`text_chunk_limit`（默认 2000）、`max_concurrent_tasks`（每机器人并发任务数，默认 4）、`max_sends_per_minute`（每会话滑动窗口限流，默认 25，0 表示不限）、`send_ack`、`ack_message`、`inbox_dir`、`http_api_enabled`（默认 true）。
- `[[wecom.bots]]`：`name`（用于 `/wecom/send` 与会话隔离）、`bot_id` / `bot_id_env`、`secret` / `secret_env`、`orca_bot`、`route`（绑定现有静态路由名，如 `default` / `work` / `strategy`）、`agent`、`enable`（默认 true）、`mention_names`、`allow_users`、`ack_message`、`welcome_message`、`user_routes`（每项支持 `userid`、`orca_bot`、`route`、`agent`）。
- 凭证读取优先级：`bot_id` / `secret` 字段 > `bot_id_env` / `secret_env` 指定的环境变量 > `WECOM_BOT_ID_<机器人名大写>` / `WECOM_SECRET_<机器人名大写>`（名字中的非字母数字字符替换为 `_`）> `WECOM_BOT_ID` / `WECOM_SECRET`。若完全不在 `[wecom]` 中写机器人，也可以只靠环境变量 `WECOM_BOT_ID` + `WECOM_SECRET`（可加 `WECOM_BOT_NAME`、`WECOM_ORCA_BOT`）启动单机器人。Secret 不会出现在日志、`wecom-check` 输出或对象 `repr` 中。
- `allow_users` 留空表示不限制发送人；填写后按 `userid`（大小写不敏感）做白名单，不匹配的消息静默丢弃并记录 `Dropping unauthorized WeCom message`。
- `orca_bot` 与 `route` 都写时，先按 `route` 查找静态路由或路由的 `bot_name`，匹配不到再按 `orca_bot` 绑定；两者都未设置或无法解析时回退到全局默认路由。

检查配置（**不会连接真实企业微信**）：

```bash
uv run wechat-orca-bridge wecom-check --config ~/.config/wechat-orca-bridge/config.toml
uv run wechat-orca-bridge wecom-check --json --check-orca
```

`wecom-check` 会校验机器人名称是否重复、BotID/Secret 是否齐全、`route` / `user_routes` 是否合理、依赖是否安装，并给出 `errors` / `warnings`；有错误时退出码为 1。

### 3. 启动

```bash
# 仅运行企业微信适配器（同时按 config.toml 启动本地 HTTP API，提供 /wecom/send；
# 如果本机已有微信 account.json，也会一并提供原有 /send）
uv run wechat-orca-bridge wecom-run --config ~/.config/wechat-orca-bridge/config.toml
uv run wechat-orca-bridge wecom-run --config ~/.config/wechat-orca-bridge/config.toml -v
```

也可以把 `[wecom] enabled = true` 写进配置后继续用 `uv run wechat-orca-bridge run`：单进程会同时跑个人微信长轮询 + 企微长连接，并共用 `127.0.0.1:8789` 提供 `/send` 与 `/wecom/send`。**若同时运行 `run` 与 `wecom-run` 两个进程，二者会争用同一个 HTTP 端口**，建议二选一；如仅需企微且不要 HTTP API，可加 `--no-http`。

### 4. 单聊 / 群聊测试

1. 在企业微信里创建一个群，把机器人拉进群；或者直接打开与机器人的单聊。
2. 单聊直接发消息：机器人默认交给绑定的 `orca_bot`（示例为 `assistant`），或按 `route` / `orca_bot` 路由；会话按 `wecom:<机器人名>:<userid>` 隔离。
3. 群聊里 `@对应机器人 <内容>`：机器人收到自己的回调；正文里的 `@机器人` 占位文本会被剥离（匹配 `mention_names` 与机器人 `name`；未匹配但位于开头且不属于已配置路由 Bot 名的 `@token` 也会在群聊中被剥离）。正文里可继续用 `/assistant`、`/work`、`/strategy` 等前缀切换路由。
4. 路由优先级：显式 `/assistant`、`/work`、`/strategy` 等前缀或 `@Bot名` > 关键词 > 发送人 `user_routes` 映射 > 机器人 `orca_bot` / `route` 绑定 > 全局默认路由。
5. 支持与个人微信一致的内置命令：`/help`、`/routes`、`/status`、`/new [路由名]`；`/new` 不带参数时清除当前绑定路由下该企微用户的会话缓存。
6. 入站图片 / 文件 / 视频按官方长连接 `url + aeskey`（AES-256-CBC，IV 取 aeskey 前 16 字节，PKCS#7 填充）解密后保存到 `inbox/<日期>/<msgid>_<文件名>` 并附在给 Agent 的提示中；下载或解密失败会优雅降级并直接回复提示。
7. 去重：按 `msgid` 使用 `state.db` 中 `wecom:<机器人名>:<msgid>` 幂等处理；读线程快速下行 ACK（流式消息 `finish=false`）后把耗时工作交给每机器人独立线程池（`max_concurrent_tasks`），同一会话串行、发送按会话限流（`max_sends_per_minute`）。

### 5. 主动推送（`/wecom/send`）

本地回环 HTTP API 提供 `POST /wecom/send`（Bearer Token 同 `[http_api].bearer_token`），按配置中的机器人名与会话发送 markdown 文本；原有微信 `POST /send` 行为不变。请求字段与错误码见[主动推送](#主动推送)。

```bash
# 单聊：chatid 填 userid，chat_type=1（或 "single"）
curl -X POST http://127.0.0.1:8789/wecom/send \
  -H "Authorization: Bearer <bearer_token>" \
  -H "Content-Type: application/json" \
  -d '{"bot": "personal", "chatid": "<USERID>", "chat_type": "single", "text": "**后台任务已完成**"}'

# 群聊：chatid 填群回调里的 chatid，chat_type=2（或 "group"）
curl -X POST http://127.0.0.1:8789/wecom/send \
  -H "Authorization: Bearer <bearer_token>" \
  -H "Content-Type: application/json" \
  -d '{"bot": "work", "chatid": "<CHATID>", "chat_type": 2, "text": "日报已生成"}'
```

注意：

- 官方要求用户先在会话中给机器人发过消息，机器人才能主动推送到该会话；单聊 `chatid` 填用户 `userid`，群聊填回调事件中的 `chatid`。
- 主动推送与回复共用频率限制（`max_sends_per_minute`，默认 25 条/分钟/会话；官方文档限制为每会话 30 条/分钟、1000 条/小时）。
- 当前 `/wecom/send` 仅支持文本（markdown）；传入 `file_path` 会返回 `400 file_push_not_supported_for_wecom`。出站文件/图片需要 `aibot_upload_media_init/chunk/finish` 分片上传换 `media_id`，尚未实现。
- `/health` 会附带 `wecom_bots` 与 `wecom_connected_bots` 便于探活。

### 6. 常驻运行

单进程模式（推荐）：在 `config.toml` 启用 `[wecom]` 后直接用 `run`，并用 `uv run wechat-orca-bridge launchd --install` 生成/安装 LaunchAgent（或参考[常驻运行](#常驻运行)里的 systemd 示例把命令换成 `run`）。

只跑企微适配器时可单独配置 macOS LaunchAgent / systemd service，示例见[常驻运行](#常驻运行)中的 `wecom-run` 模板。

### 协议实现与仍需真机实测确认的点

长连接协议层已抽象为可测试的 `WeComTransport`（真实实现基于 `websockets`，测试使用 mock transport），按官方公开字段实现，没有编造未公开命令。以下细节官方文档未完全公开或在线页面受登录限制，**首次接入真实企微时需实测确认**：

1. **消息 body 结构**：`101842` 接收消息页在未登录企微管理后台时返回空壳。当前按长连接文档示例实现 `text.content`、`image/file/video` 的 `url` + `aeskey`、`mixed.msg_item`、`voice.content`（兼容 `text`），并对 `filename`/`file_name`/`name`、`msg_item`/`items` 做了容错；需实测确认 `file` 是否带文件名字段、`mixed` 子项结构与 `voice` 文本字段名。
2. **`aeskey` 编码与填充**：文档描述 AES-256-CBC、IV 为 key 前 16 字节、PKCS#7 填充至 32 字节倍数，但未明确 `aeskey` 文本是 base64 还是 hex；当前两者都兼容，解密兼容 1..32 字节填充。需实测确认实际返回格式。
3. **回调回执语义**：官方长连接文档未说明 `aibot_msg_callback` 是否需要显式 ACK 帧；当前不编造 ACK 命令，采用「读循环不阻塞 + 立即用同一 `req_id` 发 `aibot_respond_msg` 流式 `finish=false` 的已收到提示 + 异步处理完成后用同一 `stream.id` 发 `finish=true` 最终回复」。若实测发现平台要求回调 ACK，再按实际字段补充。
4. **群聊 @ 占位格式**：官方示例为 `"@RobotA hello robot"`。当前优先按 `mention_names` 剥离，其次在群聊中剥离不属于已配置路由 `@Bot名` 的领先 `@token`；需实测确认占位使用的是机器人显示名还是其他文本。
5. **命令响应与断线**：`aibot_subscribe` / `ping` / `aibot_respond_msg` / `aibot_send_msg` 的响应按 `headers.req_id` 透传关联并记录 `errcode/errmsg`；连接异常按指数退避重连，`disconnected_event` 会触发重连（注意单 Bot 多实例互踢）。需实测心跳 30 秒与服务端超时、重连行为是否匹配线上。
6. **主动推送 `chat_type`**：按文档单聊 `chatid=userid` + `chat_type=1`，群聊 `chatid=回调 chatid` + `chat_type=2`，不传时省略字段由服务端兼容判断；需实测确认单聊/群聊解析。
7. **出站文件/图片/语音/视频**：需要 `aibot_upload_media_init` → `aibot_upload_media_chunk` → `aibot_upload_media_finish` 三步上传换 `media_id`，当前未实现，仅支持文本 markdown 主动推送与流式文本回复。

---

## 飞书自建应用机器人

飞书自建应用机器人使用官方 **WebSocket 长连接** 接收 `im.message.receive_v1` 事件，无需公网回调地址；通过 `App ID + App Secret` 换取 `tenant_access_token` 调用开放平台 API。每台机器人一条独立长连接，多个机器人可在同一进程内并发运行，多位成员可以各自创建一个飞书应用、拉进同一个群，通过 `@对应机器人` 或单聊分别路由到各自的 Orca Bot / 会话。

参考官方开放平台文档：<https://open.feishu.cn/document>（开发者后台：<https://open.feishu.cn/app>）。

### 1. 创建企业/团队并邀请成员

1. 在飞书创建（或使用已有）企业/团队（自建应用仅对本企业成员可用）。
2. 在管理后台把需要使用机器人的成员都邀请进同一个企业/团队，确保他们属于同一个 tenant。
3. 飞书桌面端/移动端都能搜到自建机器人并与其单聊、把它拉进群。

### 2. 创建自建应用并开启机器人能力

对每个机器人（如 `assistant`、`work`）各做一遍：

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

把各应用的 App Secret 放到环境变量（推荐写入 `~/.config/wechat-orca-bridge/feishu.env`，权限 `0600`）：

```bash
export FEISHU_APP_SECRET_PERSONAL='<用户 A 的自建应用的 App Secret>'
export FEISHU_APP_SECRET_WORK='<用户 B 的自建应用的 App Secret>'
```

凭证读取优先级（不会在日志/校验输出中打印 Secret 值）：

- App ID：`app_id` 字段 > `app_id_env` 指定变量 > `FEISHU_APP_ID_<BOT名大写>` / `FEISHU_BOT_ID_<BOT名大写>` > `FEISHU_APP_ID` / `FEISHU_BOT_ID`
- App Secret：`app_secret` 字段 > `app_secret_env` 指定变量 > `FEISHU_APP_SECRET_<BOT名大写>` / `FEISHU_SECRET_<BOT名大写>` > `FEISHU_APP_SECRET` / `FEISHU_SECRET`
- 若 `config.toml` 未写 `[feishu]`（或其中没有机器人）且设置了 `FEISHU_APP_ID`（或 `FEISHU_BOT_ID`）+ `FEISHU_APP_SECRET`（或 `FEISHU_SECRET`），会自动生成单机器人配置（可用 `FEISHU_BOT_NAME`、`FEISHU_ORCA_BOT`、`FEISHU_MENTION_NAMES` 微调）

`~/.config/wechat-orca-bridge/config.toml` 中追加（完整模板见 [`config.example.toml`](config.example.toml)）：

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
mention_names = ["assistant-bot"]    # 群里 @ 机器人时的显示名，可配多个
allow_users = []                     # 留空不限制；可填 open_id / user_id / union_id 白名单
ack_message = "已收到，正在转给 assistant 处理…"
welcome_message = "你好，我是 assistant，直接发消息即可。"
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
welcome_message = "你好，我是 work 助理。"

[[feishu.bots.user_routes]]
open_id = "ou_user_one_open_id"
orca_bot = "assistant"
```

字段说明：

- 顶层 `[feishu]`：`enabled`（默认有机器人时 true）、`base_url`（默认 `https://open.feishu.cn`）、`heartbeat_interval_sec`（默认 30）、`reconnect_base_delay_sec` / `reconnect_max_delay_sec`（默认 2 / 60）、`connect_timeout_sec`（默认 10）、`recv_timeout_sec`（默认 1）、`request_timeout_sec`（默认 15）、`text_chunk_limit`（默认 2000）、`max_concurrent_tasks`（默认 4）、`max_sends_per_minute`（默认 0 不限）、`send_ack`、`ack_message`、`inbox_dir`、`http_api_enabled`（默认 true）。
- `[[feishu.bots]]`：`name`、`app_id` / `app_id_env`、`app_secret` / `app_secret_env`、`bot_open_id`（可选）、`orca_bot`、`route`、`agent`、`enable`（默认 true）、`mention_names`、`allow_users`、`ack_message`、`welcome_message`、`user_routes`。
- `[[feishu.bots]]` 每个机器人独立长连接、独立 `tenant_access_token`；`name` 用于 `/feishu/send` 的 `bot` 字段与会话隔离。
- `orca_bot` 直接绑定 Orca Bot 名称；也可用 `route` 绑定 `[routes]` 里的静态路由（如 `default`、`work`、`strategy`）。两者都写时 `route` 优先作为路由名。
- `[[feishu.bots.user_routes]]` 支持 `open_id` / `openid` / `userid` / `user_id` / `union_id` 任一标识匹配发送人；优先级：显式 `/assistant` `/work` `/strategy` 等前缀或 `@Bot名` > 发送人 `user_routes` > 机器人默认 `orca_bot` / `route` > 全局默认路由。
- `allow_users` 留空允许所有能触达该应用的成员；填写后按发送人的 `open_id` / `user_id` / `union_id` 任一命中放行，否则静默丢弃并记录 `Dropping unauthorized Feishu message`。
- `mention_names` 用于识别群聊里 @ 机器人；即使不填，也会用机器人自身 `open_id`（启动时调 `GET /open-apis/bot/v3/info` 获取并缓存，或显式配置 `bot_open_id`）匹配 `mentions[].id`；若拿不到机器人 `open_id` 且 `mention_names` 也未匹配，会启用兜底逻辑，把消息开头/第一个 mention 占位符视为机器人。群聊中未 @ 机器人的消息直接忽略；其他 @ 成员保留为 `@名字`，不会把 `@_user_1` 占位符发给 Agent。
- 入站图片 / 文件 / 语音 / 视频通过 `GET /open-apis/im/v1/messages/{message_id}/resources/{file_key}?type=image|file` 下载到共享 `inbox/YYYY-MM-DD/` 并写入 prompt 的 `[已保存的本地附件]`；下载失败会回复提示而不是让任务静默失败。

### 7. 检查配置与启动

```bash
# 静态检查（不连接真实飞书）：校验机器人名、App ID/Secret、路由绑定等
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

1. **单聊测试**：在飞书搜索机器人名字（如 `assistant`）→ 直接发消息，例如 `查下今天的日程`。应很快收到 ACK（`已收到，正在处理…` 或机器人配置的 `ack_message`），随后收到 Agent 最终回复；`/help`、`/routes`、`/status`、`/new` 由内置命令直接响应，不唤醒 LLM 且不发送 ACK。
2. **群聊测试**：新建群聊，把机器人都拉进群（群设置 → 机器人 → 添加机器人）：
   - `@assistant 帮我看下需求` → 路由到 `assistant`；
   - `@work 整理下资料` → 路由到 `work`；
   - 群里不 @ 机器人的普通聊天不会触发机器人；多个机器人同时在一个群里时，飞书只会把 @ 到对应机器人的事件投递给该机器人。
3. **会话隔离**：会话键为 `feishu:<机器人名>:<发送人 open_id>`，不同机器人、不同发送人、不同路由各自维护会话；同一 `message_id` 在 SQLite 中去重（重复投递只处理一次）。
4. **回复链路与话题（thread）**：机器人的 ACK、内置命令回复、最终回复以及长文本分段全部走官方「回复消息」接口 `POST /open-apis/im/v1/messages/:message_id/reply`（不再用 `im/v1/messages` 往群顶层另发消息）。
   - **群聊**：设置 `reply_in_thread: true`，回复目标为触发消息的 `message_id`，ACK 与最终结果（含分段）都回复同一条触发消息，因此落在同一个话题内。
   - **已在话题中的消息**：优先以 `root_id` 作为路径 `message_id` 继续回复在既有话题里（避免又开新话题）；无 `root_id` 时使用 `parent_id`；事件只有 `thread_id` 时先通过 `GET /open-apis/im/v1/messages?container_id_type=thread&container_id=<thread_id>&sort_type=ByCreateTimeAsc&page_size=1` 解析根消息并回复根消息；都无法解析时回退到触发消息。
   - **单聊（p2p）**：同样使用「回复消息」接口回复原消息，但 `reply_in_thread: false`，保持普通单聊回复。
   - **失败降级**：若飞书返回 `230071`（群不支持话题回复）或 `230072`（聚合消息不支持话题回复），记录明确日志后按官方文档改用非话题回复（`reply_in_thread: false`）重试；其他回复接口失败也会记录错误日志并降级为直接向 `chat_id` / `open_id` 发送，避免消息静默丢失。

### 9. 主动推送（`/feishu/send`）

本地回环 HTTP API 提供 `POST /feishu/send`（Bearer Token 同 `[http_api].bearer_token`），原有 `/send` 与 `/wecom/send` 行为不变：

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

### 10. 常驻运行

单进程模式（推荐）：在 `config.toml` 启用 `[feishu]` 后继续使用现有的 `run` 与 `launchd` / `launchd --install`，无需新增 plist 或 service。

只跑飞书适配器时，可参考[常驻运行](#常驻运行)中的 `feishu-run` LaunchAgent / systemd 模板。

### 协议实现与真机实测注意点

- 长连接与 REST 调用遵循飞书官方公开接口：`POST /open-apis/auth/v3/tenant_access_token/internal`（`tenant_access_token` 缓存至过期前、失效错误码自动刷新并重试一次）、`GET /open-apis/bot/v3/info`、`POST /open-apis/im/v1/messages?receive_id_type=...`（主动推送/降级发送）、`POST /open-apis/im/v1/messages/{message_id}/reply`（回复原消息，群聊带 `reply_in_thread: true`）、`GET /open-apis/im/v1/messages?container_id_type=thread&container_id={thread_id}`（解析话题根消息）、`GET /open-apis/im/v1/messages/{message_id}/resources/{file_key}?type=...`。
- 长连接端点发现使用 `POST {base_url}/callback/ws/endpoint`，帧为 `lark-oapi` 官方 protobuf `Frame`，事件解析复用官方 `EventDispatcherHandler`；心跳为 `type=ping/pong` 控制帧，事件处理完成后回 `{"code":200}` ACK 帧。官方 SDK 自带 `lark.ws.Client` 使用模块级全局 asyncio loop，无法在同一进程并行多个机器人，因此本适配器按每机器人独立同步 WebSocket 传输层复用其协议类型与事件分发器，多机器人可同时在线；断线按指数退避（默认 2s 起步、上限 60s）重连，成功连接后重置退避。
- 首次接入真实飞书时建议重点确认：
  1. 应用已发布版本且权限生效；事件订阅方式为「使用长连接接收事件」并已添加 `im.message.receive_v1`。
  2. 群聊 @ 机器人的 `mentions[]` 结构与显示名是否匹配 `mention_names`；如显示名不一致，可填写 `bot_open_id` 或保证 `bot/v3/info` 返回的机器人 `open_id` 可正常匹配。
  3. 图片/文件/语音/视频的 `message_type` 与 `content` 字段、`resources` 下载 `type=image|file` 及返回的 `Content-Type` 是否符合预期；群聊中 ACK/最终回复是否通过回复消息接口 + `reply_in_thread: true` 正确落在触发消息的话题内（若群不支持话题回复，确认 `230071` 降级为非话题回复且日志清晰）。
  4. 单聊/群聊中机器人被 @、被拉入群、被移除等事件按平台当前策略投递；`im.message.receive_v1` 中 `chat_type`（`p2p` / `group`）、`sender.sender_type`（忽略 `app` 自身消息）与 `sender_id` 字段。
  5. 消息频率限制、长回复分段（`text_chunk_limit`）与 `tenant_access_token` 过期刷新；如网络需要代理或国际版 Lark，设置 `base_url = "https://open.larksuite.com"` 并确认本机可直连 WS 与 Open API。
  6. 单元测试仅使用 mock HTTP/事件/WebSocket，未连接真实飞书；真实环境不要把真实密钥写入仓库或 `config.toml`。

---

## 常驻运行

### macOS（launchd）

个人微信（以及同进程启用的企微/飞书）可以直接用 CLI 生成 LaunchAgent：

```bash
# 预览 plist 内容（不写文件）
uv run wechat-orca-bridge launchd

# 写入 ~/Library/LaunchAgents/com.example.wechat-orca-bridge.plist
uv run wechat-orca-bridge launchd --install

# 手动指定项目工作目录（决定 .venv/bin/wechat-orca-bridge 的位置）
uv run wechat-orca-bridge launchd --install --workdir /path/to/wechat-orca-bridge

# 启动与停止
launchctl load -w ~/Library/LaunchAgents/com.example.wechat-orca-bridge.plist
launchctl unload -w ~/Library/LaunchAgents/com.example.wechat-orca-bridge.plist
```

生成的 plist：

- `Label` 为 `com.example.wechat-orca-bridge`，执行 `wechat-orca-bridge run`；
- `RunAtLoad` 与 `KeepAlive` 为 true；
- 日志写到 `~/.local/share/wechat-orca-bridge/logs/bridge.stdout.log` 和 `bridge.stderr.log`；
- `EnvironmentVariables.PATH` 取自生成 plist 时的当前 shell `PATH`——请先在能正常找到 `orca` 的 shell 中生成，或手动补全 plist 里的 `PATH`。

只跑企业微信或只跑飞书适配器时，可以手动创建单独的 LaunchAgent（把 `/path/to/your/home` 换成你的主目录绝对路径——launchd plist 不支持 `~`；也可用 `launchd --install` 生成后再改）：

`~/Library/LaunchAgents/com.example.wechat-orca-bridge-wecom.plist`：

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
    <!-- 也可把 WECOM_SECRET_* 写在这里，或在 EnvironmentFile/启动环境中提供 -->
  </dict>
</dict>
</plist>
```

`~/Library/LaunchAgents/com.example.wechat-orca-bridge-feishu.plist` 只需把 `Label`、命令与日志名换成 `com.example.wechat-orca-bridge-feishu`、`feishu-run`、`feishu.stdout.log` / `feishu.stderr.log`，并在 `EnvironmentVariables` 里加上 `FEISHU_APP_SECRET_PERSONAL` / `FEISHU_APP_SECRET_WORK` 等：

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
    <key>FEISHU_APP_SECRET_PERSONAL</key><string>替换为用户 A 应用的 App Secret</string>
    <key>FEISHU_APP_SECRET_WORK</key><string>替换为用户 B 应用的 App Secret</string>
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

说明：单进程模式（`run`）已经会启动配置里启用的适配器，推荐优先用单进程，避免多个进程争用 `127.0.0.1:8789`。

### Linux（systemd）

仓库不提供自动生成 systemd 的 CLI，可按下面模板手写 user service（以 `wecom-run` 为例；飞书把名字和命令换成 `feishu` / `feishu-run`，单进程把命令换成 `run`）。`WorkingDirectory` 与 `ExecStart` 里的 `/opt/wechat-orca-bridge` 换成你的实际项目路径，`%h` 是 systemd 自动展开的用户主目录：

`~/.config/systemd/user/wechat-orca-bridge-wecom.service`：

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
# wecom.env 中放 WECOM_SECRET_*（或 FEISHU_APP_SECRET_*），权限建议 0600
systemctl --user daemon-reload
systemctl --user enable --now wechat-orca-bridge-wecom.service
journalctl --user -u wechat-orca-bridge-wecom.service -f
```

---

## 排障 FAQ

### 提示未登录 / 找不到 `account.json`

- `status`：`微信登录:   未登录（请先运行 \`uv run wechat-orca-bridge login\`）`
- `run`：`错误：尚未登录微信 iLink Bot，请先运行 \`uv run wechat-orca-bridge login\`。`（退出码 1）
- `send`：`错误：尚未登录微信 iLink Bot，请先运行 \`login\`。`（退出码 1）

处理：运行 `uv run wechat-orca-bridge login` 重新绑定，确认 `~/.config/wechat-orca-bridge/account.json` 存在且权限为 `0600`、包含 `bot_token` 与 `ilink_bot_id`。如果登录报 `QR login timed out waiting for confirmation.`，请在 8 分钟内完成扫码确认；连续出现 `QR login stopped after 3 refreshes (expired)` 或 `(verify_code_blocked)` 时重新运行 `login`；若报 `Bot is already bound (binded_redirect); no new credentials issued.`，说明该机器人已绑定过，不会重复下发凭证（使用已有 `account.json` 或换一个新的机器人）。

### 微信里发消息没反应 / 不在白名单

- 个人微信：日志出现 `Dropping unauthorized inbound message from='<id>'`。检查 `config.toml` 顶层 `allow_from`：
  - 为空时是 fail-closed，所有人都会被拒绝；`run` 启动时会打印 `警告：当前 allow_from 为空（fail-closed），所有入站消息都会被拒绝。`
  - 登录时只有在 `allow_from` 为空的情况下才会自动写入扫码账号的 `ilink_user_id`；如果复制示例后保留了占位符（非空），需要手动把 `status` 里的 `owner=<你的 ilink_user_id>` 填进 `allow_from`。
- 企业微信：日志出现 `Dropping unauthorized WeCom message (bot=... from=...)`。检查该 `[[wecom.bots]]` 的 `allow_users`（留空不限制；填写后必须精确命中 `userid`，大小写不敏感）。
- 飞书：日志出现 `Dropping unauthorized Feishu message (bot=... from=...)`。检查该 `[[feishu.bots]]` 的 `allow_users`（留空不限制；填 `open_id` / `user_id` / `union_id` 任一即可）。飞书群聊消息没有 @ 到机器人会被忽略（debug 日志 `Ignoring Feishu group message without bot mention`）。
- 主动推送目标不在 `allow_from`：CLI 输出 `发送失败: Recipient '<id>' is not in allow_from`；HTTP `/send` 返回 `403`。

### 主动推送失败 / 不在回复窗口（`ret=-2`）

- 现象：CLI `send` 输出 `发送失败: ... ret=-2 ...`；HTTP `/send` 返回 `500`，`error` 中包含 `ret=-2`。这表示 `context_token` 已过期或无效。
- 原因：iLink 是答复模式，主动推送必须带上该用户最近一次入站消息的 `context_token`（缓存于 `state.db` 的 `context_tokens`）。约 2 天没有收到该用户的新消息后，token 可能过期。从未给机器人发过消息的用户没有缓存的 token，也无法凭空发起会话。
- 处理：**先在微信里给机器人发任意一条消息**（任意文字即可）刷新 `context_token`，再重试 `send` / `POST /send`。可以用 `status` 看 `Context Token 数`，或用 `send` 返回的 `"used_context_token"` 判断是否带上了 token；临时调试也可用 `--context-token` / 请求体 `context_token` 手动指定。
- 企业微信：官方要求用户先在会话中给机器人发过消息；若机器人未连接会返回 `503`（`WeCom bot '<name>' is not connected`），用 `GET /health` 的 `wecom_connected_bots` 检查。
- 飞书：确认 `to` / `chat_type` 对应的 `receive_id_type` 正确、应用有发消息权限且机器人在目标会话中；失败会返回 `503`。

### HTTP API 端口被占用

- 默认端口 `127.0.0.1:8789` 同一时间只能被一个进程监听。常见于同时启动 `run` 和 `wecom-run` / `feishu-run`。
- `wecom-run` / `feishu-run` 遇到端口占用时不会退出，而是记录警告并继续运行但不提供 HTTP API：`... HTTP API could not bind 127.0.0.1:8789 (...); continuing without HTTP push. If ... already running, enable [wecom] there instead.`
- `run` 遇到端口占用会直接启动失败（抛出 `OSError`，macOS 上为 `[Errno 48] Address already in use`）。
- 处理：只保留一个提供 HTTP API 的进程（推荐把 `[wecom]` / `[feishu]` 合并到单个 `run`）；给 `wecom-run` / `feishu-run` 加 `--no-http`；或修改 `[http_api].port`，也可以清理旧进程（如 `lsof -nP -iTCP:8789 -sTCP:LISTEN` 查看占用者）。

### 找不到 `orca` CLI / Orca 调用失败

- 现象：`status --check-orca` 显示 `Orca 检查:  失败 (...)`（例如 `[Errno 2] No such file or directory: 'orca'`）；微信里收到 `⚠️ [<route>] 调度 Orca 时出错：...`；`@Bot名` 提示 `⚠️ 查询本地 Orca Bot 列表失败（无法解析 @<名字>）：...`。
- 处理：确认 `orca` 在 `PATH` 中且 `orca bot list --json` 能正常返回；或设置 `ORCA_CLI_COMMAND=/path/to/orca`。如果通过 launchd / systemd 运行，确认服务环境的 `PATH` 包含 `orca`（launchd plist 的 `PATH` 取自生成时的 shell，可手动补全）。
- Bot 路由报 `Bot '<name>' has no open chats.`：检查 `[routes.<name>].bot_name` 是否与 `orca bot list --json` 的名字一致，并确认该 Bot 在 Orca 中有打开中的聊天（优先使用 Home Chat）。路由或 Bot 改名后可用 `/new <路由名>` 清掉旧缓存。
- `worktree` 路由启动失败（`Orca command failed (agent launch ...): ...`）：检查 `worktree_selector` / `repo_path` 路径是否存在（`orca worktree list --json` 可辅助确认）。
- 等待超时：微信里收到 `⏳ [<route>] 任务仍在 Orca 后台处理中（会话 \`...\`，请求 \`...\`）。...`，说明任务超过 `poll.wait_timeout_sec`（上限 600 秒）仍在执行；任务仍在 Orca 中继续，可以稍后在 Orca 查看或在微信里继续追问。Orca 报错则回复 `⚠️ [<route>] Orca 处理失败：...`。

### `wecom-check` / `feishu-check` 报错，或 `run` 日志提示适配器被禁用

- `wecom-check` / `feishu-check` 有错误时退出码为 1，常见报错：
  - `未配置企业微信机器人：请在 config.toml 中添加 [[wecom.bots]]，或设置环境变量 WECOM_BOT_ID 与 WECOM_SECRET`
  - `机器人 '<name>' 缺少 BotID（bot_id / bot_id_env）` / `机器人 '<name>' 缺少 Secret（请设置 secret / secret_env=...）`
  - `未配置飞书机器人：请在 config.toml 中添加 [[feishu.bots]]，或设置环境变量 FEISHU_APP_ID 与 FEISHU_APP_SECRET`
  - `机器人 '<name>' 缺少 App ID（app_id / app_id_env）` / `机器人 '<name>' 缺少 App Secret（请设置 app_secret / app_secret_env=...）`
  - `缺少 websockets 依赖` / `缺少 lark-oapi 依赖`（重新 `uv sync`）
- 用 `config.example.toml` 原样启动 `run` 时，`[wecom]` / `[feishu]` 默认启用但凭证是占位符，日志会出现 `WeCom adapter disabled for this run: ...` / `Feishu adapter disabled for this run: ...`。只用个人微信时把对应段改成 `enabled = false`；使用适配器时按对应章节填好凭证并用 `wecom-check` / `feishu-check` 验证通过。

### iLink 返回 `-14`（凭证失效冷却）

`getupdates` 返回 `ret`/`errcode` 为 `-14` 时，网桥日志记录 `iLink -14 stale token cooldown activated for 1 hour`，进入 1 小时冷却，期间不再轮询；`status` 显示 `-14 冷却: 激活中 (until_ms=...)`，聊天里 `/status` 显示 `-14 冷却截止(ms)`。处理：重新运行 `uv run wechat-orca-bridge login` 刷新凭证；冷却窗口 1 小时后自动结束。

### 聊天里回复慢、分段或收不到 ACK

- 内置命令不发送 ACK；带附件的消息、`worktree` 路由或配置了 `ack_message` 的普通消息会先发 ACK 再异步处理。
- 回复超过 `text_chunk_limit`（默认 2000）会自动拆成多条消息发送。
- 同一条消息重复投递会按 `message_id` / `msgid` / `message_id` 在 `state.db` 去重；如果反复收到旧消息，检查是否有多个进程同时使用同一账号（同一 BotID 在企微只能有一条长连接，新连接会踢掉旧连接）。

---

## 测试

```bash
uv run pytest -v
```

测试套件使用 mock 的 HTTP、WebSocket、protobuf 帧和 Orca CLI 响应，不会连接真实的微信、企业微信、飞书或 Orca 服务。覆盖范围包括：

- 三个适配器的协议解析与帧构造（个人微信 iLink、企微长连接、飞书长连接 protobuf 帧）；
- 配置加载、校验与凭证读取优先级（含密钥脱敏）；
- 路由优先级、内置命令、`@Bot名` 动态路由与提示词构造；
- 媒体加解密、CDN 上传下载与附件落盘；
- 会话持久化、去重、`-14` 冷却与多轮复用；
- 飞书回复消息接口（话题内回复、thread 根消息解析、`230071`/`230072` 降级）；
- 主动推送接口（`/send`、`/wecom/send`、`/feishu/send` 的鉴权与错误码）与 CLI 行为。

CI（`.github/workflows/ci.yml`）在 Ubuntu 上使用 Python 3.12 / 3.13 运行 `uv sync --locked` 和 `uv run pytest -v`。

---

## License

[MIT](LICENSE) © 2026 Chen Chen
