"""CLI entry point for wechat-orca-bridge."""

from __future__ import annotations

import argparse
import json
import logging
import os
import plistlib
import signal
import sys
from pathlib import Path

from .bridge import BridgeService
from .config import (
    DEFAULT_BASE_URL,
    DEFAULT_CDN_BASE_URL,
    get_account_path,
    get_config_dir,
    get_config_path,
    get_data_dir,
    get_state_db_path,
    load_account,
    load_or_init_config,
    save_account,
    seed_allow_from_if_empty,
)
from .http_api import NotifyDispatcher
from .ilink_client import ILinkClient, QrLoginError, render_qr_terminal, save_qr_png
from .orca_runner import OrcaRunner
from .state import StateStore
from .wecom_service import WeComService, validate_wecom_config
from .feishu_service import FeishuService, validate_feishu_config


def _setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _cmd_login(args: argparse.Namespace) -> int:
    cfg = load_or_init_config()
    qr_png_path = Path(args.qr_out).expanduser() if args.qr_out else None

    def _on_qr(qr_content: str, _qr_token: str) -> None:
        print("\n请使用微信扫描下方二维码完成 iLink Bot 绑定：\n")
        print(render_qr_terminal(qr_content))
        print(f"备用二维码链接: {qr_content}")
        if qr_png_path is not None:
            saved = save_qr_png(qr_content, qr_png_path)
            print(f"已导出二维码 PNG: {saved}")
        print()

    def _on_status(status: str) -> None:
        labels = {
            "wait": "等待扫码...",
            "scaned": "已扫码，请在手机微信上确认登录...",
            "scaned_but_redirect": "已扫码，正在重定向到目标机房...",
            "expired": "二维码已过期，正在刷新...",
            "verify_code_blocked": "PIN 验证失败次数过多，正在刷新二维码...",
            "confirmed": "登录已确认！",
        }
        print(f"[iLink] {labels.get(status, status)}")

    with ILinkClient(
        base_url=DEFAULT_BASE_URL,
        cdn_base_url=DEFAULT_CDN_BASE_URL,
        route_tag=cfg.route_tag,
    ) as client:
        try:
            creds = client.login_with_qr(
                on_qr=_on_qr,
                read_verify_code=lambda prompt: input(prompt),
                on_status=_on_status,
            )
        except QrLoginError as exc:
            print(f"登录失败: {exc}", file=sys.stderr)
            return 1

    account_path = save_account(creds)
    cfg, seeded = seed_allow_from_if_empty(creds.ilink_user_id)

    print("\n✅ 微信 iLink Bot 登录成功！")
    print(f"  - Bot ID:      {creds.ilink_bot_id}")
    print(f"  - 扫码用户 ID: {creds.ilink_user_id or '(未知)'}")
    print(f"  - API Base:    {creds.base_url}")
    print(f"  - 凭证路径:    {account_path} (权限 0600)")
    print(f"  - 配置文件:    {get_config_path()}")
    if seeded:
        print(f"  - 白名单已自动初始化: allow_from = {cfg.allow_from}")
    else:
        print(f"  - 当前白名单: allow_from = {cfg.allow_from}")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    cfg = load_or_init_config()
    account = load_account()
    state = StateStore(get_state_db_path())
    try:
        cursor = state.get_cursor()
        cooldown = state.get_cooldown_until_ms()
        tokens = state.list_context_tokens()
        sessions = state.list_route_sessions()
    finally:
        state.close()

    orca_bots: list[str] = []
    orca_error: str | None = None
    if args.check_orca:
        try:
            bots = OrcaRunner().list_bots()
            orca_bots = [str(b.get("name")) for b in bots]
        except Exception as exc:
            orca_error = str(exc)

    if args.json:
        payload = {
            "logged_in": account is not None,
            "account_path": str(get_account_path()),
            "config_path": str(get_config_path()),
            "state_db_path": str(get_state_db_path()),
            "ilink_bot_id": account.ilink_bot_id if account else None,
            "ilink_user_id": account.ilink_user_id if account else None,
            "base_url": account.base_url if account else None,
            "allow_from": cfg.allow_from,
            "inbox_dir": str(cfg.inbox_dir),
            "http_api": {
                "enabled": cfg.http_api.enabled,
                "url": f"http://{cfg.http_api.host}:{cfg.http_api.port}/send",
            },
            "cursor_present": bool(cursor),
            "cooldown_until_ms": cooldown,
            "context_tokens": len(tokens),
            "route_sessions": sessions,
            **({"orca_bots": orca_bots} if args.check_orca else {}),
            **({"orca_error": orca_error} if orca_error else {}),
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    print("=== wechat-orca-bridge 状态 ===")
    print(f"配置目录:   {get_config_dir()}")
    print(f"数据目录:   {get_data_dir()}")
    print(f"收件箱目录: {cfg.inbox_dir}")
    if account:
        print(f"微信登录:   已登录 (bot={account.ilink_bot_id}, owner={account.ilink_user_id})")
        print(f"API Base:   {account.base_url}")
    else:
        print(f"微信登录:   未登录（请先运行 `uv run wechat-orca-bridge login`）")
    print(f"白名单:     {cfg.allow_from or '[] (空：默认拒绝所有消息)'}")
    print(
        f"HTTP API:   http://{cfg.http_api.host}:{cfg.http_api.port}/send"
        + (" (已启用)" if cfg.http_api.enabled else " (已禁用)")
    )
    print(f"同步游标:   {'已持久化' if cursor else '空（首次同步）'}")
    if cooldown > 0:
        print(f"-14 冷却:   激活中 (until_ms={cooldown})")
    print(f"Context Token 数: {len(tokens)}")
    print(f"活跃路由会话数:   {len(sessions)}")
    for s in sessions:
        print(f"  - [{s['route_name']}] {s['wechat_user_id']} -> {s['orca_session_id']}")
    if args.check_orca:
        if orca_error:
            print(f"Orca 检查:  失败 ({orca_error})")
        else:
            print(f"Orca Bots:  {', '.join(orca_bots) or '(无)'}")
    return 0


def _cmd_routes(args: argparse.Namespace) -> int:
    cfg = load_or_init_config()
    state = StateStore(get_state_db_path())
    try:
        sessions = state.list_route_sessions()
    finally:
        state.close()

    if args.json:
        print(json.dumps({"routes": cfg.to_toml_dict()["routes"], "sessions": sessions}, indent=2, ensure_ascii=False))
        return 0

    print("=== 已配置路由 ===")
    for name, route in cfg.routes.items():
        prefixes = ", ".join(route.prefixes) if route.prefixes else "(default)"
        target = (
            f"bot:{route.bot_name}"
            if route.target_type == "bot"
            else f"worktree:{route.worktree_selector or route.repo_path} (agent={route.agent})"
        )
        print(f"- {name}: prefixes=[{prefixes}] -> {target}")
        if route.description:
            print(f"    说明: {route.description}")
        if route.keywords:
            print(f"    关键词: {', '.join(route.keywords)}")

    if sessions:
        print("\n=== 已持久化会话映射 ===")
        for s in sessions:
            print(f"- {s['route_name']} ({s['wechat_user_id']}) -> {s['orca_session_id']}")
    return 0


def _cmd_send(args: argparse.Namespace) -> int:
    cfg = load_or_init_config()
    account = load_account()
    if not account:
        print("错误：尚未登录微信 iLink Bot，请先运行 `login`。", file=sys.stderr)
        return 1

    text = args.text or ""
    if args.text_file:
        text = Path(args.text_file).expanduser().read_text(encoding="utf-8")

    state = StateStore(get_state_db_path())
    try:
        dispatcher = NotifyDispatcher(account, cfg, state)
        result = dispatcher.send(
            to_user_id=args.to,
            text=text,
            file_path=args.file,
            context_token=args.context_token,
        )
    except Exception as exc:
        print(f"发送失败: {exc}", file=sys.stderr)
        return 1
    finally:
        state.close()

    print(json.dumps(result, ensure_ascii=False))
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    _setup_logging(verbose=args.verbose)
    cfg = load_or_init_config()
    account = load_account()
    if not account:
        print("错误：尚未登录微信 iLink Bot，请先运行 `uv run wechat-orca-bridge login`。", file=sys.stderr)
        return 1

    if not cfg.allow_from:
        print(
            f"警告：当前 allow_from 为空（fail-closed），所有入站消息都会被拒绝。\n"
            f"请编辑 {get_config_path()} 添加你的 ilink_user_id，或重新运行 login。",
            file=sys.stderr,
        )

    state = StateStore(get_state_db_path())
    service = BridgeService(account=account, config=cfg, state=state)

    def _handle_signal(signum: int, _frame: object) -> None:
        logging.getLogger(__name__).info("Received signal %d, shutting down...", signum)
        service.stop()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        service.run_forever()
    finally:
        state.close()
    return 0


def _cmd_wecom_check(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser() if args.config else None
    if config_path is not None and not config_path.exists():
        print(f"错误：配置文件不存在: {config_path}", file=sys.stderr)
        return 1
    cfg = load_or_init_config(config_path=config_path)
    errors, warnings = validate_wecom_config(cfg)

    orca_bots: list[str] = []
    orca_error: str | None = None
    if args.check_orca:
        try:
            orca_bots = [str(b.get("name")) for b in OrcaRunner().list_bots() if b.get("name")]
        except Exception as exc:
            orca_error = str(exc)
            warnings.append(f"查询本地 Orca Bot 列表失败: {exc}")
        else:
            for bot in cfg.wecom.enabled_bots():
                targets = [bot.orca_bot] if bot.orca_bot else []
                targets.extend(m.orca_bot for m in bot.user_routes if m.orca_bot)
                for target in targets:
                    if target and target not in orca_bots:
                        warnings.append(
                            f"机器人 '{bot.name}' 绑定的 Orca Bot '{target}' 未出现在 `orca bot list` 中"
                        )

    inbox_dir = str(cfg.wecom.inbox_dir or cfg.inbox_dir)
    payload = {
        "ok": not errors,
        "config_path": str(config_path or get_config_path()),
        "data_dir": str(get_data_dir()),
        "state_db_path": str(get_state_db_path()),
        "inbox_dir": inbox_dir,
        "websocket_url": cfg.wecom.ws_url,
        "enabled": cfg.wecom.enabled,
        "bots": [
            {
                "name": bot.name,
                "bot_id": bot.resolve_bot_id() or None,
                "enabled": bot.enable,
                "secret_configured": bool(bot.resolve_secret()),
                "secret_source": bot.secret_source(),
                "orca_bot": bot.orca_bot,
                "route": bot.route,
                "agent": bot.agent,
                "mention_names": list(bot.mention_names),
                "allow_users": list(bot.allow_users),
                "user_routes": [
                    {
                        "userid": m.userid,
                        "orca_bot": m.orca_bot,
                        "route": m.route,
                        "agent": m.agent,
                    }
                    for m in bot.user_routes
                ],
            }
            for bot in cfg.wecom.bots
        ],
        "errors": errors,
        "warnings": warnings,
        **({"orca_bots": orca_bots} if args.check_orca else {}),
        **({"orca_error": orca_error} if orca_error else {}),
    }

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0 if not errors else 1

    print("=== 企业微信智能机器人配置检查 ===")
    print(f"配置文件:   {payload['config_path']}")
    print(f"收件箱目录: {inbox_dir}")
    print(f"WebSocket:  {cfg.wecom.ws_url}")
    print(f"已启用:     {'是' if cfg.wecom.enabled else '否'}")
    if not cfg.wecom.bots:
        print("机器人:     (无)")
    for bot in cfg.wecom.bots:
        bot_id = bot.resolve_bot_id() or "(缺失)"
        secret_state = (
            f"已配置 ({bot.secret_source()})" if bot.resolve_secret() else "未配置"
        )
        target = bot.route or bot.orca_bot or "(默认路由)"
        print(
            f"- {bot.name}: bot_id={bot_id} secret={secret_state} "
            f"target={target} enabled={'yes' if bot.enable else 'no'}"
        )
        for mapping in bot.user_routes:
            print(
                f"    user_route: {mapping.userid} -> "
                f"{mapping.route or mapping.orca_bot or '(未设置)'}"
            )
    for warning in warnings:
        print(f"⚠️  {warning}")
    for error in errors:
        print(f"❌ {error}", file=sys.stderr)
    if not errors:
        print("✅ 配置检查通过（未连接真实企业微信）")
    return 0 if not errors else 1


def _cmd_wecom_run(args: argparse.Namespace) -> int:
    _setup_logging(verbose=args.verbose)
    config_path = Path(args.config).expanduser() if args.config else None
    if config_path is not None and not config_path.exists():
        print(f"错误：配置文件不存在: {config_path}", file=sys.stderr)
        return 1
    cfg = load_or_init_config(config_path=config_path)
    errors, warnings = validate_wecom_config(cfg)
    for warning in warnings:
        logging.getLogger(__name__).warning("%s", warning)
    if errors:
        for error in errors:
            print(f"配置错误: {error}", file=sys.stderr)
        return 1

    state = StateStore(get_state_db_path())
    service = WeComService(config=cfg, state=state)
    account = load_account()
    dispatcher = NotifyDispatcher(account, cfg, state) if account else None

    def _handle_signal(signum: int, _frame: object) -> None:
        logging.getLogger(__name__).info("Received signal %d, shutting down...", signum)
        service.stop()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        service.run_forever(
            start_http=not args.no_http,
            wechat_account=account,
            wechat_dispatcher=dispatcher,
        )
    finally:
        state.close()
    return 0


def _cmd_feishu_check(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser() if args.config else None
    if config_path is not None and not config_path.exists():
        print(f"错误：配置文件不存在: {config_path}", file=sys.stderr)
        return 1
    cfg = load_or_init_config(config_path=config_path)
    errors, warnings = validate_feishu_config(cfg)

    orca_bots: list[str] = []
    orca_error: str | None = None
    if args.check_orca:
        try:
            orca_bots = [str(b.get("name")) for b in OrcaRunner().list_bots() if b.get("name")]
        except Exception as exc:
            orca_error = str(exc)
            warnings.append(f"查询本地 Orca Bot 列表失败: {exc}")
        else:
            for bot in cfg.feishu.enabled_bots():
                targets = [bot.orca_bot] if bot.orca_bot else []
                targets.extend(m.orca_bot for m in bot.user_routes if m.orca_bot)
                for target in targets:
                    if target and target not in orca_bots:
                        warnings.append(
                            f"机器人 '{bot.name}' 绑定的 Orca Bot '{target}' 未出现在 `orca bot list` 中"
                        )

    inbox_dir = str(cfg.feishu.inbox_dir or cfg.inbox_dir)
    payload = {
        "ok": not errors,
        "config_path": str(config_path or get_config_path()),
        "data_dir": str(get_data_dir()),
        "state_db_path": str(get_state_db_path()),
        "inbox_dir": inbox_dir,
        "base_url": cfg.feishu.base_url,
        "enabled": cfg.feishu.enabled,
        "bots": [
            {
                "name": bot.name,
                "app_id": bot.resolve_app_id() or None,
                "enabled": bot.enable,
                "secret_configured": bool(bot.resolve_app_secret()),
                "secret_source": bot.secret_source(),
                "orca_bot": bot.orca_bot,
                "route": bot.route,
                "agent": bot.agent,
                "bot_open_id": bot.bot_open_id or None,
                "mention_names": list(bot.mention_names),
                "allow_users": list(bot.allow_users),
                "user_routes": [
                    {
                        "userid": m.userid,
                        "orca_bot": m.orca_bot,
                        "route": m.route,
                        "agent": m.agent,
                    }
                    for m in bot.user_routes
                ],
            }
            for bot in cfg.feishu.bots
        ],
        "errors": errors,
        "warnings": warnings,
        **({"orca_bots": orca_bots} if args.check_orca else {}),
        **({"orca_error": orca_error} if orca_error else {}),
    }

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0 if not errors else 1

    print("=== 飞书自建应用机器人配置检查 ===")
    print(f"配置文件:   {payload['config_path']}")
    print(f"收件箱目录: {inbox_dir}")
    print(f"API Base:   {cfg.feishu.base_url}")
    print(f"已启用:     {'是' if cfg.feishu.enabled else '否'}")
    if not cfg.feishu.bots:
        print("机器人:     (无)")
    for bot in cfg.feishu.bots:
        app_id = bot.resolve_app_id() or "(缺失)"
        secret_state = (
            f"已配置 ({bot.secret_source()})" if bot.resolve_app_secret() else "未配置"
        )
        target = bot.route or bot.orca_bot or "(默认路由)"
        print(
            f"- {bot.name}: app_id={app_id} secret={secret_state} "
            f"target={target} enabled={'yes' if bot.enable else 'no'}"
        )
        for mapping in bot.user_routes:
            print(
                f"    user_route: {mapping.userid} -> "
                f"{mapping.route or mapping.orca_bot or '(未设置)'}"
            )
    for warning in warnings:
        print(f"⚠️  {warning}")
    for error in errors:
        print(f"❌ {error}", file=sys.stderr)
    if not errors:
        print("✅ 配置检查通过（未连接真实飞书）")
    return 0 if not errors else 1


def _cmd_feishu_run(args: argparse.Namespace) -> int:
    _setup_logging(verbose=args.verbose)
    config_path = Path(args.config).expanduser() if args.config else None
    if config_path is not None and not config_path.exists():
        print(f"错误：配置文件不存在: {config_path}", file=sys.stderr)
        return 1
    cfg = load_or_init_config(config_path=config_path)
    errors, warnings = validate_feishu_config(cfg)
    for warning in warnings:
        logging.getLogger(__name__).warning("%s", warning)
    if errors:
        for error in errors:
            print(f"配置错误: {error}", file=sys.stderr)
        return 1

    state = StateStore(get_state_db_path())
    service = FeishuService(config=cfg, state=state)
    account = load_account()
    dispatcher = NotifyDispatcher(account, cfg, state) if account else None

    def _handle_signal(signum: int, _frame: object) -> None:
        logging.getLogger(__name__).info("Received signal %d, shutting down...", signum)
        service.stop()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        service.run_forever(
            start_http=not args.no_http,
            wechat_account=account,
            wechat_dispatcher=dispatcher,
        )
    finally:
        state.close()
    return 0


def _build_launchd_plist(workdir: Path, executable: Path) -> bytes:
    log_dir = get_data_dir() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    plist_obj = {
        "Label": "com.example.wechat-orca-bridge",
        "ProgramArguments": [str(executable), "run"],
        "WorkingDirectory": str(workdir),
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(log_dir / "bridge.stdout.log"),
        "StandardErrorPath": str(log_dir / "bridge.stderr.log"),
        "EnvironmentVariables": {
            "PATH": os.environ.get("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"),
        },
    }
    return plistlib.dumps(plist_obj)


def _cmd_launchd(args: argparse.Namespace) -> int:
    workdir = Path(args.workdir).expanduser().resolve() if args.workdir else Path.cwd()
    venv_bin = workdir / ".venv" / "bin" / "wechat-orca-bridge"
    executable = venv_bin if venv_bin.exists() else Path(sys.argv[0]).resolve()
    plist_bytes = _build_launchd_plist(workdir, executable)

    plist_path = Path.home() / "Library" / "LaunchAgents" / "com.example.wechat-orca-bridge.plist"
    if args.install:
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        plist_path.write_bytes(plist_bytes)
        print(f"已写入 LaunchAgent: {plist_path}")
        print(f"启动命令: launchctl load -w {plist_path}")
        print(f"停止命令: launchctl unload -w {plist_path}")
        return 0

    print(plist_bytes.decode("utf-8"))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wechat-orca-bridge",
        description="Connect personal WeChat (Tencent iLink Bot) to local Orca bots and project agents.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_login = sub.add_parser("login", help="QR-code login to Tencent iLink Bot")
    p_login.add_argument("--qr-out", help="Optional PNG path to save the login QR code")
    p_login.set_defaults(func=_cmd_login)

    p_status = sub.add_parser("status", help="Show account, config, and session state")
    p_status.add_argument("--json", action="store_true", help="Output JSON")
    p_status.add_argument("--check-orca", action="store_true", help="Also query local Orca bots")
    p_status.set_defaults(func=_cmd_status)

    p_routes = sub.add_parser("routes", help="Show configured routes and active Orca sessions")
    p_routes.add_argument("--json", action="store_true", help="Output JSON")
    p_routes.set_defaults(func=_cmd_routes)

    p_run = sub.add_parser("run", help="Run the iLink long-poll daemon and HTTP notify server")
    p_run.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    p_run.set_defaults(func=_cmd_run)

    p_send = sub.add_parser("send", help="Proactively send a text or file to a WeChat user")
    p_send.add_argument("--to", help="Target ilink_user_id (optional if allow_from has 1 user)")
    p_send.add_argument("--text", default="", help="Message text to send")
    p_send.add_argument("--text-file", help="Read message text from file")
    p_send.add_argument("--file", help="Optional local image/video/file to upload and send")
    p_send.add_argument("--context-token", help="Override context_token (defaults to cached token)")
    p_send.set_defaults(func=_cmd_send)

    p_launchd = sub.add_parser("launchd", help="Generate or install macOS LaunchAgent plist")
    p_launchd.add_argument("--workdir", help="Project working directory")
    p_launchd.add_argument("--install", action="store_true", help="Write plist to ~/Library/LaunchAgents/")
    p_launchd.set_defaults(func=_cmd_launchd)

    p_wecom_check = sub.add_parser(
        "wecom-check", help="Validate WeCom intelligent-bot config (no network connection)"
    )
    p_wecom_check.add_argument("--config", help="Path to config.toml (defaults to standard config dir)")
    p_wecom_check.add_argument("--json", action="store_true", help="Output JSON")
    p_wecom_check.add_argument("--check-orca", action="store_true", help="Also query local Orca bots")
    p_wecom_check.set_defaults(func=_cmd_wecom_check)

    p_wecom_run = sub.add_parser(
        "wecom-run", help="Run WeCom intelligent-bot long connections and HTTP push API"
    )
    p_wecom_run.add_argument("--config", help="Path to config.toml (defaults to standard config dir)")
    p_wecom_run.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    p_wecom_run.add_argument("--no-http", action="store_true", help="Do not start local HTTP push API")
    p_wecom_run.set_defaults(func=_cmd_wecom_run)

    p_feishu_check = sub.add_parser(
        "feishu-check", help="Validate Feishu self-built app bot config (no network connection)"
    )
    p_feishu_check.add_argument("--config", help="Path to config.toml (defaults to standard config dir)")
    p_feishu_check.add_argument("--json", action="store_true", help="Output JSON")
    p_feishu_check.add_argument("--check-orca", action="store_true", help="Also query local Orca bots")
    p_feishu_check.set_defaults(func=_cmd_feishu_check)

    p_feishu_run = sub.add_parser(
        "feishu-run", help="Run Feishu bot long connections and HTTP push API"
    )
    p_feishu_run.add_argument("--config", help="Path to config.toml (defaults to standard config dir)")
    p_feishu_run.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    p_feishu_run.add_argument("--no-http", action="store_true", help="Do not start local HTTP push API")
    p_feishu_run.set_defaults(func=_cmd_feishu_run)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
