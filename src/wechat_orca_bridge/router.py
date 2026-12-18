"""Message routing, built-in bridge commands, and prompt formatting."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from .config import (
    DEFAULT_STRATEGY_PATH,
    AccountCredentials,
    BridgeConfig,
    FeishuBotConfig,
    FeishuUserRouteConfig,
    RouteConfig,
    WeComBotConfig,
    WeComUserRouteConfig,
)
from .ilink_client import ExtractedMessage
from .state import StateStore

_AT_MENTION_RE = re.compile(r"^@([^\s:：]+)(?:[\s:：]+(.*))?$", re.DOTALL)


@dataclass
class BuiltinCommandResult:
    handled: bool
    reply_text: str = ""


@dataclass
class RouteMatch:
    route: RouteConfig
    body_text: str
    matched_by: str  # "prefix" | "keyword" | "at_bot" | "default" | "binding"


@dataclass
class RouteResolution:
    match: RouteMatch | None = None
    unknown_bot_name: str | None = None
    hint_text: str = ""


def parse_at_mention(text: str) -> tuple[str, str] | None:
    """Parse leading '@<bot_name> <rest>' (supports space, newline, ':', '：', or bare '@<name>')."""
    raw = (text or "").strip()
    m = _AT_MENTION_RE.match(raw)
    if not m:
        return None
    name = m.group(1).strip()
    body = (m.group(2) or "").lstrip(" \t\r\n:：")
    if not name:
        return None
    return name, body


def _match_static_prefix(raw: str, config: BridgeConfig) -> RouteMatch | None:
    lower_raw = raw.lower()
    prefix_candidates: list[tuple[str, RouteConfig]] = []
    for route in config.routes.values():
        for prefix in route.prefixes:
            p = prefix.strip()
            if p:
                prefix_candidates.append((p, route))
    prefix_candidates.sort(key=lambda item: len(item[0]), reverse=True)

    for prefix, route in prefix_candidates:
        lp = prefix.lower()
        if lower_raw == lp:
            return RouteMatch(route=route, body_text="", matched_by="prefix")
        if lower_raw.startswith(lp) and len(raw) > len(prefix):
            next_ch = raw[len(prefix)]
            if next_ch.isspace() or next_ch in {":", "："}:
                remainder = raw[len(prefix) :].lstrip(" \t\r\n:：")
                return RouteMatch(route=route, body_text=remainder, matched_by="prefix")
    return None


def _match_keyword(raw: str, config: BridgeConfig) -> RouteMatch | None:
    lower_raw = raw.lower()
    for route in config.routes.values():
        for kw in route.keywords:
            k = kw.strip()
            if k and k.lower() in lower_raw:
                return RouteMatch(route=route, body_text=raw, matched_by="keyword")
    return None


def _default_route(config: BridgeConfig) -> RouteConfig:
    return config.routes.get(config.default_route) or next(iter(config.routes.values()))


def _safe_fetch_bots(list_bots_fn: Callable[[], list[dict[str, Any]]] | None) -> list[dict[str, Any]] | None:
    if list_bots_fn is None:
        return None
    try:
        return list_bots_fn()
    except Exception:
        return None


def format_unknown_bot_reply(
    unknown_name: str,
    config: BridgeConfig,
    bots: list[dict[str, Any]] | None = None,
) -> str:
    default_route = _default_route(config)
    default_bot = default_route.bot_name or default_route.name

    available: list[str] = []
    seen_bots: set[str] = set()

    for rname, route in config.routes.items():
        if route.target_type == "bot" and route.bot_name:
            bname = route.bot_name.strip()
            slash_p = [p for p in route.prefixes if p.startswith("/")]
            at_p = [p for p in route.prefixes if p.startswith("@")]
            at_label = f"@{bname}（默认）" if rname == config.default_route else (at_p[0] if at_p else f"@{bname}")
            parts = slash_p[:1] + [at_label]
            available.append(" / ".join(parts))
            seen_bots.add(bname.lower())
        elif route.prefixes:
            slash_p = [p for p in route.prefixes if p.startswith("/")]
            at_p = [p for p in route.prefixes if p.startswith("@")]
            parts = slash_p[:1] + at_p[:1]
            if not parts:
                parts = route.prefixes[:2]
            available.append(" / ".join(parts))

    if bots:
        for b in bots:
            bname = str(b.get("name") or "").strip()
            if not bname or bname.lower() in seen_bots:
                continue
            label = f"@{bname}（默认）" if bname == default_bot else f"@{bname}"
            available.append(label)
            seen_bots.add(bname.lower())

    available_str = "、".join(available) if available else f"/assistant / @{default_bot}（默认）"
    return (
        f"未找到名为 @{unknown_name} 的 Bot。\n"
        f"当前可用：{available_str}。\n"
        f"常用唤醒词：/assistant、/work、/strategy（也支持 @Bot名）；不加前缀默认由 {default_bot} 处理；发送 /routes 查看完整列表。"
    )


def parse_builtin_command(
    text: str,
    user_id: str,
    config: BridgeConfig,
    state: StateStore,
    account: AccountCredentials | None = None,
    list_bots_fn: Callable[[], list[dict[str, Any]]] | None = None,
    *,
    platform_label: str = "微信",
    default_route_name: str | None = None,
) -> BuiltinCommandResult:
    """Handle /help, /routes, /status, and /new without waking an LLM."""
    stripped = (text or "").strip()
    if not stripped.startswith("/"):
        return BuiltinCommandResult(handled=False)

    parts = stripped.split(None, 1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd == "/help":
        default_route = _default_route(config)
        default_label = default_route.bot_name or default_route.name
        lines = [
            "🤖 wechat-orca-bridge 可用命令与路由：",
            "",
            "【内置命令】",
            "• /help — 查看帮助与路由列表",
            "• /routes — 查看当前路由规则与 Orca Bots",
            "• /status — 查看网桥状态与当前会话映射",
            "• /new [路由名] — 重置指定路由会话（默认重置 default）",
            "",
            "【快捷唤醒前缀（推荐）】",
            f"• 直接发消息 或 /assistant <内容> → {default_label}（默认入口）",
            "• /work <内容> → work（工作项目路由）",
            "• /strategy <内容> → strategy（调研资料归档与策略分析）",
            "",
            "【@Bot 兼容路由】",
            "• @<Bot名> <内容> → 直连任意本地 Orca Bot（如 @assistant、@work、@strategy）",
            "",
            "【已配置路由】",
        ]
        for rname, route in config.routes.items():
            prefixes = " / ".join(route.prefixes) if route.prefixes else "(默认兜底)"
            target = route.bot_name or route.worktree_selector or route.repo_path or "-"
            desc = f" — {route.description}" if route.description else ""
            lines.append(f"• {rname} [{prefixes}] -> {target}{desc}")

        bots = _safe_fetch_bots(list_bots_fn)
        if bots:
            lines.append("")
            lines.append("【当前 Orca Bots】")
            for b in bots:
                bname = str(b.get("name") or "").strip()
                agent = str(b.get("agent") or "claude").strip()
                paused = "（已暂停）" if b.get("paused") else ""
                default_tag = "（默认）" if bname == default_label else ""
                if bname:
                    lines.append(f"• @{bname}{default_tag} ({agent}){paused}")

        return BuiltinCommandResult(handled=True, reply_text="\n".join(lines))

    if cmd == "/routes":
        default_route = _default_route(config)
        default_label = default_route.bot_name or default_route.name
        lines = ["📍 当前路由配置："]
        for rname, route in config.routes.items():
            prefixes = ", ".join(route.prefixes) if route.prefixes else "(default)"
            keywords = f" | 关键词: {', '.join(route.keywords)}" if route.keywords else ""
            target = (
                f"bot:{route.bot_name}"
                if route.target_type == "bot"
                else f"worktree:{route.worktree_selector or route.repo_path}"
            )
            lines.append(f"• {rname}: 前缀 [{prefixes}]{keywords} -> {target}")

        bots = _safe_fetch_bots(list_bots_fn)
        if bots:
            lines.append("")
            lines.append("🤖 当前本地 Orca Bots（支持 @Bot名 直连）：")
            for b in bots:
                bname = str(b.get("name") or "").strip()
                agent = str(b.get("agent") or "claude").strip()
                paused = "（已暂停）" if b.get("paused") else ""
                default_tag = "（默认）" if bname == default_label else ""
                if bname:
                    lines.append(f"• @{bname}{default_tag} ({agent}){paused}")
        return BuiltinCommandResult(handled=True, reply_text="\n".join(lines))

    if cmd == "/status":
        sessions = state.list_route_sessions(user_id)
        cooldown_ms = state.get_cooldown_until_ms()
        lines = [
            "📊 wechat-orca-bridge 运行状态：",
            f"• Bot ID: {account.ilink_bot_id if account else '未登录'}",
            f"• 当前{platform_label}用户: {user_id}",
            f"• 收件箱目录: {config.inbox_dir}",
            f"• HTTP 推送 API: http://{config.http_api.host}:{config.http_api.port}/send"
            if config.http_api.enabled
            else "• HTTP 推送 API: 已禁用",
            f"• -14 冷却截止(ms): {cooldown_ms}" if cooldown_ms > 0 else "• 会话状态: 正常",
            "",
            "【当前活跃 Orca 会话映射】",
        ]
        if sessions:
            for row in sessions:
                lines.append(f"• {row['route_name']} -> {row['orca_session_id']}")
        else:
            lines.append("• 暂无缓存会话（将在下次对话时自动连接或创建）")
        return BuiltinCommandResult(handled=True, reply_text="\n".join(lines))

    if cmd == "/new":
        target_route = arg or default_route_name or config.default_route
        if target_route.startswith("@") and len(target_route) > 1:
            target_route = target_route[1:]

        resolved_key: str | None = None
        if target_route in config.routes:
            resolved_key = target_route
        else:
            existing = {row["route_name"] for row in state.list_route_sessions(user_id)}
            if target_route in existing:
                resolved_key = target_route
            elif f"bot:{target_route}" in existing:
                resolved_key = f"bot:{target_route}"
            else:
                # Also match static route by bot_name (e.g. `/new work`)
                for rname, rcfg in config.routes.items():
                    if rcfg.bot_name and rcfg.bot_name.lower() == target_route.lower():
                        resolved_key = rname
                        break

        if not resolved_key:
            available = ", ".join(config.routes.keys())
            return BuiltinCommandResult(
                handled=True,
                reply_text=f"未找到路由 '{target_route}'。可用路由：{available}",
            )
        cleared = state.clear_route_session(resolved_key, user_id)
        route_cfg = config.routes.get(resolved_key)
        if route_cfg and route_cfg.target_type == "worktree":
            note = "下次发送消息时将在工作区启动全新 Orca 对话。"
        else:
            note = "下次发送消息时将重新连接该 Bot 的当前会话。"
        prefix = "已清除缓存会话。" if cleared else "当前没有已缓存的会话。"
        return BuiltinCommandResult(
            handled=True,
            reply_text=f"✅ [{resolved_key}] {prefix}{note}",
        )

    return BuiltinCommandResult(handled=False)


def resolve_route(text: str, config: BridgeConfig) -> RouteMatch:
    """Resolve which configured static route handles this inbound message."""
    raw = (text or "").strip()

    prefix_match = _match_static_prefix(raw, config)
    if prefix_match is not None:
        return prefix_match

    keyword_match = _match_keyword(raw, config)
    if keyword_match is not None:
        return keyword_match

    return RouteMatch(route=_default_route(config), body_text=raw, matched_by="default")


def resolve_inbound_route(
    text: str,
    config: BridgeConfig,
    *,
    list_bots_fn: Callable[[], list[dict[str, Any]]] | None = None,
) -> RouteResolution:
    """Resolve static prefix, dynamic '@bot' mention, keyword, or default route."""
    raw = (text or "").strip()

    # 1. Static prefix match (longest prefix first, with token boundary check)
    prefix_match = _match_static_prefix(raw, config)
    if prefix_match is not None:
        return RouteResolution(match=prefix_match)

    # 2. Leading @<name> mention -> check static bot_name first, then dynamic `orca bot list`
    mention = parse_at_mention(raw)
    if mention is not None:
        at_name, remainder = mention
        at_lower = at_name.lower()

        for route in config.routes.values():
            if route.target_type == "bot" and route.bot_name and route.bot_name.strip().lower() == at_lower:
                return RouteResolution(
                    match=RouteMatch(route=route, body_text=remainder, matched_by="at_bot")
                )

        if list_bots_fn is None:
            return RouteResolution(
                unknown_bot_name=at_name,
                hint_text=format_unknown_bot_reply(at_name, config, None),
            )

        try:
            bots = list_bots_fn()
        except Exception as exc:
            return RouteResolution(
                unknown_bot_name=at_name,
                hint_text=f"⚠️ 查询本地 Orca Bot 列表失败（无法解析 @{at_name}）：{exc}",
            )

        matched_bot: dict[str, Any] | None = None
        for b in bots:
            bname = str(b.get("name") or "").strip()
            if bname == at_name:
                matched_bot = b
                break
        if matched_bot is None:
            for b in bots:
                bname = str(b.get("name") or "").strip()
                if bname and bname.lower() == at_lower:
                    matched_bot = b
                    break

        if matched_bot is not None:
            bot_name = str(matched_bot["name"]).strip()
            bot_agent = str(matched_bot.get("agent") or "claude").strip() or "claude"
            dyn_route = RouteConfig(
                name=f"bot:{bot_name}",
                target_type="bot",
                bot_name=bot_name,
                agent=bot_agent,
                ack_message=f"已收到，正在转给 {bot_name} 处理…",
                description=f"动态 @Bot 路由：{bot_name}",
            )
            return RouteResolution(
                match=RouteMatch(route=dyn_route, body_text=remainder, matched_by="at_bot")
            )

        return RouteResolution(
            unknown_bot_name=at_name,
            hint_text=format_unknown_bot_reply(at_name, config, bots),
        )

    # 3. Keyword match
    keyword_match = _match_keyword(raw, config)
    if keyword_match is not None:
        return RouteResolution(match=keyword_match)

    # 4. Default route
    return RouteResolution(
        match=RouteMatch(route=_default_route(config), body_text=raw, matched_by="default")
    )


def _route_for_orca_bot(
    config: BridgeConfig,
    orca_bot: str,
    *,
    agent: str | None = None,
    ack_message: str | None = None,
    binding_bot_name: str | None = None,
) -> RouteConfig:
    bot_name = orca_bot.strip()
    for route in config.routes.values():
        if route.target_type == "bot" and route.bot_name and route.bot_name.strip().lower() == bot_name.lower():
            if ack_message and ack_message != route.ack_message:
                return replace(route, ack_message=ack_message)
            return route
    return RouteConfig(
        name=f"bot:{bot_name}",
        target_type="bot",
        bot_name=bot_name,
        agent=(agent or "claude"),
        ack_message=ack_message or f"已收到，正在转给 {bot_name} 处理…",
        description=f"{binding_bot_name or 'WeCom'} 绑定路由：{bot_name}",
    )


def _resolve_binding_target(
    config: BridgeConfig,
    *,
    orca_bot: str | None,
    route: str | None,
    agent: str | None,
    ack_message: str | None,
    binding_bot_name: str | None,
) -> RouteConfig | None:
    if route:
        if route in config.routes:
            rcfg = config.routes[route]
            if ack_message and ack_message != rcfg.ack_message:
                return replace(rcfg, ack_message=ack_message)
            return rcfg
        for rcfg in config.routes.values():
            if rcfg.bot_name and rcfg.bot_name.strip().lower() == route.strip().lower():
                if ack_message and ack_message != rcfg.ack_message:
                    return replace(rcfg, ack_message=ack_message)
                return rcfg
    if orca_bot:
        return _route_for_orca_bot(
            config,
            orca_bot,
            agent=agent,
            ack_message=ack_message,
            binding_bot_name=binding_bot_name,
        )
    if route:
        # Tolerate `route = "某Bot名"` when no matching route name exists.
        return _route_for_orca_bot(
            config,
            route,
            agent=agent,
            ack_message=ack_message,
            binding_bot_name=binding_bot_name,
        )
    return None


def resolve_wecom_binding(
    config: BridgeConfig,
    bot: WeComBotConfig,
    userid: str,
) -> RouteConfig:
    """Resolve the sender/bot default route for a WeCom bot (without explicit prefix)."""
    user_route: WeComUserRouteConfig | None = bot.find_user_route(userid)
    if user_route is not None:
        resolved = _resolve_binding_target(
            config,
            orca_bot=user_route.orca_bot,
            route=user_route.route,
            agent=user_route.agent or bot.agent,
            ack_message=bot.ack_message,
            binding_bot_name=bot.name,
        )
        if resolved is not None:
            return resolved
    resolved = _resolve_binding_target(
        config,
        orca_bot=bot.orca_bot,
        route=bot.route,
        agent=bot.agent,
        ack_message=bot.ack_message,
        binding_bot_name=bot.name,
    )
    if resolved is not None:
        return resolved
    return _default_route(config)


def resolve_wecom_inbound_route(
    text: str,
    config: BridgeConfig,
    bot: WeComBotConfig,
    userid: str,
    *,
    list_bots_fn: Callable[[], list[dict[str, Any]]] | None = None,
) -> RouteResolution:
    """Resolve a WeCom message: explicit prefix/@/keyword first, then bot/sender binding."""
    raw = (text or "").strip()

    prefix_match = _match_static_prefix(raw, config)
    if prefix_match is not None:
        return RouteResolution(match=prefix_match)

    mention = parse_at_mention(raw)
    if mention is not None:
        resolved = resolve_inbound_route(raw, config, list_bots_fn=list_bots_fn)
        if resolved.match is not None or resolved.unknown_bot_name:
            return resolved

    keyword_match = _match_keyword(raw, config)
    if keyword_match is not None:
        return RouteResolution(match=keyword_match)

    binding = resolve_wecom_binding(config, bot, userid)
    return RouteResolution(
        match=RouteMatch(route=binding, body_text=raw, matched_by="binding")
    )


def resolve_feishu_binding(
    config: BridgeConfig,
    bot: FeishuBotConfig,
    sender: str | list[str] | tuple[str, ...],
) -> RouteConfig:
    """Resolve the sender/bot default route for a Feishu bot (without explicit prefix).

    ``sender`` may be a single ID or the sender's open_id/user_id/union_id list;
    ``[[feishu.bots.user_routes]]`` entries match any of them.
    """
    user_route: FeishuUserRouteConfig | None = bot.find_user_route(sender)
    if user_route is not None:
        resolved = _resolve_binding_target(
            config,
            orca_bot=user_route.orca_bot,
            route=user_route.route,
            agent=user_route.agent or bot.agent,
            ack_message=bot.ack_message,
            binding_bot_name=bot.name,
        )
        if resolved is not None:
            return resolved
    resolved = _resolve_binding_target(
        config,
        orca_bot=bot.orca_bot,
        route=bot.route,
        agent=bot.agent,
        ack_message=bot.ack_message,
        binding_bot_name=bot.name,
    )
    if resolved is not None:
        return resolved
    return _default_route(config)


def resolve_feishu_inbound_route(
    text: str,
    config: BridgeConfig,
    bot: FeishuBotConfig,
    sender: str | list[str] | tuple[str, ...],
    *,
    list_bots_fn: Callable[[], list[dict[str, Any]]] | None = None,
) -> RouteResolution:
    """Resolve a Feishu message: explicit prefix/@/keyword first, then bot/sender binding."""
    raw = (text or "").strip()

    prefix_match = _match_static_prefix(raw, config)
    if prefix_match is not None:
        return RouteResolution(match=prefix_match)

    mention = parse_at_mention(raw)
    if mention is not None:
        resolved = resolve_inbound_route(raw, config, list_bots_fn=list_bots_fn)
        if resolved.match is not None or resolved.unknown_bot_name:
            return resolved

    keyword_match = _match_keyword(raw, config)
    if keyword_match is not None:
        return RouteResolution(match=keyword_match)

    binding = resolve_feishu_binding(config, bot, sender)
    return RouteResolution(
        match=RouteMatch(route=binding, body_text=raw, matched_by="binding")
    )


def build_agent_prompt(
    message: ExtractedMessage,
    route_match: RouteMatch,
    config: BridgeConfig,
    *,
    platform: str = "WeChat",
    push_hint: str | None = None,
) -> str:
    """Build a structured prompt for the target Orca bot or worktree agent."""
    route = route_match.route
    sections: list[str] = []
    is_wechat = platform == "WeChat"
    is_feishu = platform.strip().lower() == "feishu"
    if is_wechat:
        reply_channel = "微信"
        platform_label = platform
        user_id_label = "微信用户 ID"
    elif is_feishu:
        reply_channel = "飞书"
        platform_label = "飞书"
        user_id_label = "飞书用户 ID"
    else:
        reply_channel = "企业微信"
        platform_label = f"{platform} 平台"
        user_id_label = f"{platform} 用户 ID"

    sections.append(
        f"[{platform} Bridge 入站消息]\n"
        f"- 路由: {route.name} ({route.description or route.target_type})\n"
        f"- {user_id_label}: {message.from_user_id}\n"
        f"- 消息 ID: {message.msg_id}"
    )

    if message.quote_texts:
        quotes = "\n".join(f"  > {q}" for q in message.quote_texts)
        sections.append(f"[引用消息上下文]\n{quotes}")

    body = route_match.body_text.strip()
    # Include voice transcription if prefix stripped left body empty or message had voice text
    if not body and message.voice_texts:
        body = "\n".join(f"[语音转文字] {vt}" for vt in message.voice_texts)
    elif message.voice_texts and route_match.matched_by in {"prefix", "at_bot"}:
        # Prefix/@bot already stripped from text; ensure voice texts aren't lost
        for vt in message.voice_texts:
            if vt not in body:
                body = f"{body}\n[语音转文字] {vt}".strip()

    if body:
        sections.append(f"[用户内容]\n{body}")
    elif message.media_files:
        sections.append("[用户内容]\n（用户仅发送了媒体/文件附件，未附带文字说明。）")
    else:
        sections.append("[用户内容]\n（用户仅发送了路由指令，未附带额外文字。）")

    if message.media_files:
        file_lines = []
        for mf in message.media_files:
            file_lines.append(f"- {mf.path} (原文件名: {mf.filename}, 类型: {mf.item_type})")
        media_heading = "已保存的本地附件" if is_feishu else "已解密保存的本地附件"
        sections.append(
            f"[{media_heading}]\n"
            f"目录: {config.inbox_dir}\n" + "\n".join(file_lines)
        )

    if route.name == "strategy" or (
        route.repo_path and Path(route.repo_path).name == "strategy"
    ):
        repo_dir = route.repo_path or DEFAULT_STRATEGY_PATH
        sections.append(
            "[strategy 处理要求]\n"
            f"1. 如上方包含本地附件，请先读取这些文件，并将其作为调研资料归档到 `{repo_dir}/research/competitors/`（或按仓内 `CLAUDE.md` 约定的 `research/` 目录结构保存，同时保留来源日期与摘要索引）。\n"
            "2. 对材料与用户问题进行提炼分析，结合 `strategy` 现有上下文给出判断与行动建议。\n"
            f"3. 你的最终回复将直接发回用户{reply_channel}，请结构清晰、重点突出、篇幅精炼。"
        )
    elif route.target_type == "bot":
        http_hint = (
            f"POST http://{config.http_api.host}:{config.http_api.port}/send "
            f"(Header `Authorization: Bearer {config.http_api.bearer_token}`, JSON `{{\"to\": \"{message.from_user_id}\", \"text\": \"...\"}}`)"
            if config.http_api.enabled
            else "本地 HTTP API 未开启"
        )
        if route.name == "default" or route.bot_name == "assistant":
            collab_line = (
                f"- 你是用户的**默认助理与{reply_channel}默认入口**；如涉及工作项目（`~/projects/strategy` 等），"
                "可通过 `orca` CLI 协同 `work`（`bot:work`）或 `strategy`（`~/projects/strategy`）。\n"
            )
        elif route.name == "work" or route.bot_name == "work":
            collab_line = (
                "- 你是用户的**工作助理**，负责工作项目（如 `~/projects/strategy` 等）；"
                "如上方包含本地附件，请先读取并按对应项目规范处理。涉及个人事务可协同 `assistant`（`bot:assistant`）。\n"
            )
        else:
            collab_line = (
                f"- 你当前作为 `{route.bot_name or route.name}` 处理来自{platform_label}的专项请求。\n"
            )
        if push_hint:
            proactive_line = f"- 若有耗时后台任务需要事后主动推回{reply_channel}，可调用 {push_hint}。"
        else:
            proactive_line = (
                f"- 若有耗时后台任务需要事后主动推回{reply_channel}，"
                f"可调用 `wechat-orca-bridge send --to {message.from_user_id} --text \"...\"` 或 {http_hint}。"
            )
        sections.append(
            f"[{platform} Bridge 协作说明]\n"
            f"- 你的直接回复会自动通过{reply_channel}发回给 `{message.from_user_id}`。\n"
            + collab_line
            + proactive_line
        )

    if route.system_hint:
        sections.append(f"[附加指令]\n{route.system_hint}")

    return "\n\n".join(sections)
