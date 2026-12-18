"""Configuration and credential storage for wechat-orca-bridge."""

from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import tomli_w

DEFAULT_BASE_URL = "https://ilinkai.weixin.qq.com"
DEFAULT_CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"
DEFAULT_STRATEGY_PATH = "~/projects/strategy"
DEFAULT_WECOM_WS_URL = "wss://openws.work.weixin.qq.com"
DEFAULT_FEISHU_BASE_URL = "https://open.feishu.cn"


def _env_slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "_", value).upper()


def get_config_dir() -> Path:
    override = os.environ.get("WECHAT_ORCA_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "wechat-orca-bridge"


def get_data_dir() -> Path:
    override = os.environ.get("WECHAT_ORCA_DATA_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local" / "share" / "wechat-orca-bridge"


def get_account_path(config_dir: Path | None = None) -> Path:
    return (config_dir or get_config_dir()) / "account.json"


def get_config_path(config_dir: Path | None = None) -> Path:
    return (config_dir or get_config_dir()) / "config.toml"


def get_state_db_path(data_dir: Path | None = None) -> Path:
    return (data_dir or get_data_dir()) / "state.db"


def _atomic_write_private(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.chmod(tmp_name, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
        os.chmod(path, mode)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@dataclass
class AccountCredentials:
    bot_token: str
    ilink_bot_id: str
    ilink_user_id: str
    base_url: str = DEFAULT_BASE_URL
    cdn_base_url: str = DEFAULT_CDN_BASE_URL

    def to_dict(self) -> dict[str, str]:
        return {
            "bot_token": self.bot_token,
            "ilink_bot_id": self.ilink_bot_id,
            "ilink_user_id": self.ilink_user_id,
            "base_url": self.base_url,
            "cdn_base_url": self.cdn_base_url,
        }

    @classmethod
    def from_dict(cls, data: dict) -> AccountCredentials:
        return cls(
            bot_token=str(data["bot_token"]),
            ilink_bot_id=str(data["ilink_bot_id"]),
            ilink_user_id=str(data.get("ilink_user_id", "")),
            base_url=str(data.get("base_url") or DEFAULT_BASE_URL).rstrip("/"),
            cdn_base_url=str(data.get("cdn_base_url") or DEFAULT_CDN_BASE_URL).rstrip("/"),
        )


def load_account(path: Path | None = None) -> AccountCredentials | None:
    target = path or get_account_path()
    if not target.exists():
        return None
    raw = json.loads(target.read_text(encoding="utf-8"))
    if not raw.get("bot_token") or not raw.get("ilink_bot_id"):
        return None
    return AccountCredentials.from_dict(raw)


def save_account(creds: AccountCredentials, path: Path | None = None) -> Path:
    target = path or get_account_path()
    _atomic_write_private(target, json.dumps(creds.to_dict(), indent=2, ensure_ascii=False) + "\n")
    return target


@dataclass
class WeComUserRouteConfig:
    """Per-sender routing override inside one WeCom bot."""

    userid: str
    orca_bot: str | None = None
    route: str | None = None
    agent: str | None = None


@dataclass
class WeComBotConfig:
    name: str
    bot_id: str = ""
    secret: str = field(default="", repr=False)
    secret_env: str | None = None
    bot_id_env: str | None = None
    orca_bot: str | None = None
    route: str | None = None
    agent: str = "claude"
    enable: bool = True
    mention_names: list[str] = field(default_factory=list)
    allow_users: list[str] = field(default_factory=list)
    ack_message: str | None = None
    welcome_message: str | None = None
    user_routes: list[WeComUserRouteConfig] = field(default_factory=list)

    def resolve_bot_id(self) -> str:
        if self.bot_id.strip():
            return self.bot_id.strip()
        if self.bot_id_env:
            return os.environ.get(self.bot_id_env, "").strip()
        specific = os.environ.get(f"WECOM_BOT_ID_{_env_slug(self.name)}", "").strip()
        return specific or os.environ.get("WECOM_BOT_ID", "").strip()

    def resolve_secret(self) -> str:
        if self.secret.strip():
            return self.secret.strip()
        if self.secret_env:
            return os.environ.get(self.secret_env, "").strip()
        specific = os.environ.get(f"WECOM_SECRET_{_env_slug(self.name)}", "").strip()
        return specific or os.environ.get("WECOM_SECRET", "").strip()

    def secret_source(self) -> str:
        """Describe where the secret comes from without ever returning its value."""
        if self.secret.strip():
            return "config"
        if self.secret_env:
            return f"env:{self.secret_env}"
        if os.environ.get(f"WECOM_SECRET_{_env_slug(self.name)}", "").strip():
            return f"env:WECOM_SECRET_{_env_slug(self.name)}"
        return "env:WECOM_SECRET"

    def find_user_route(self, userid: str) -> WeComUserRouteConfig | None:
        uid = (userid or "").strip()
        if not uid:
            return None
        for mapping in self.user_routes:
            if mapping.userid == uid:
                return mapping
        for mapping in self.user_routes:
            if mapping.userid.lower() == uid.lower():
                return mapping
        return None

    def is_user_allowed(self, userid: str) -> bool:
        uid = (userid or "").strip()
        if not uid:
            return False
        if not self.allow_users:
            return True
        return uid in self.allow_users or uid.lower() in {u.lower() for u in self.allow_users}


@dataclass
class WeComConfig:
    enabled: bool = False
    bots: list[WeComBotConfig] = field(default_factory=list)
    ws_url: str = DEFAULT_WECOM_WS_URL
    heartbeat_interval_sec: float = 30.0
    reconnect_base_delay_sec: float = 2.0
    reconnect_max_delay_sec: float = 60.0
    connect_timeout_sec: float = 10.0
    recv_timeout_sec: float = 1.0
    text_chunk_limit: int = 2000
    max_concurrent_tasks: int = 4
    max_sends_per_minute: int = 25
    send_ack: bool = True
    ack_message: str = "已收到，正在处理…"
    inbox_dir: Path | None = None
    http_api_enabled: bool = True

    def enabled_bots(self) -> list[WeComBotConfig]:
        return [b for b in self.bots if b.enable]


def _parse_wecom_user_routes(raw: object) -> list[WeComUserRouteConfig]:
    mappings: list[WeComUserRouteConfig] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            uid = str(item.get("userid") or item.get("user_id") or "").strip()
            if not uid:
                continue
            mappings.append(
                WeComUserRouteConfig(
                    userid=uid,
                    orca_bot=(str(item.get("orca_bot")) if item.get("orca_bot") else None),
                    route=(str(item.get("route")) if item.get("route") else None),
                    agent=(str(item.get("agent")) if item.get("agent") else None),
                )
            )
    elif isinstance(raw, dict):
        for uid_raw, val in raw.items():
            uid = str(uid_raw).strip()
            if not uid:
                continue
            if isinstance(val, str):
                mappings.append(WeComUserRouteConfig(userid=uid, orca_bot=val))
            elif isinstance(val, dict):
                mappings.append(
                    WeComUserRouteConfig(
                        userid=uid,
                        orca_bot=(str(val.get("orca_bot")) if val.get("orca_bot") else None),
                        route=(str(val.get("route")) if val.get("route") else None),
                        agent=(str(val.get("agent")) if val.get("agent") else None),
                    )
                )
    return mappings


def _load_wecom_bots(wecom_raw: dict) -> list[WeComBotConfig]:
    bots: list[WeComBotConfig] = []
    bots_raw = wecom_raw.get("bots") or []
    if isinstance(bots_raw, list):
        for idx, item in enumerate(bots_raw):
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            bot_id = str(item.get("bot_id") or "").strip()
            if not name:
                name = f"bot{idx + 1}"
            bots.append(
                WeComBotConfig(
                    name=name,
                    bot_id=bot_id,
                    secret=str(item.get("secret") or ""),
                    secret_env=(str(item.get("secret_env")).strip() if item.get("secret_env") else None),
                    bot_id_env=(str(item.get("bot_id_env")).strip() if item.get("bot_id_env") else None),
                    orca_bot=(str(item.get("orca_bot")).strip() if item.get("orca_bot") else None),
                    route=(str(item.get("route")).strip() if item.get("route") else None),
                    agent=str(item.get("agent") or "claude"),
                    enable=bool(item.get("enable", True)),
                    mention_names=[str(x).strip() for x in item.get("mention_names", []) if str(x).strip()],
                    allow_users=[str(x).strip() for x in item.get("allow_users", []) if str(x).strip()],
                    ack_message=(str(item.get("ack_message")) if item.get("ack_message") else None),
                    welcome_message=(str(item.get("welcome_message")) if item.get("welcome_message") else None),
                    user_routes=_parse_wecom_user_routes(item.get("user_routes") or item.get("users")),
                )
            )
    return bots


def _load_wecom_config(wecom_raw: dict | None) -> WeComConfig:
    if not isinstance(wecom_raw, dict):
        # Environment-only fallback for single-bot setups:
        # WECOM_BOT_ID + WECOM_SECRET (+ optional WECOM_BOT_NAME / WECOM_ORCA_BOT).
        env_bot_id = os.environ.get("WECOM_BOT_ID", "").strip()
        env_secret = os.environ.get("WECOM_SECRET", "").strip()
        if env_bot_id and env_secret:
            name = os.environ.get("WECOM_BOT_NAME", "").strip() or "default"
            return WeComConfig(
                enabled=True,
                bots=[
                    WeComBotConfig(
                        name=name,
                        bot_id=env_bot_id,
                        secret=env_secret,
                        orca_bot=os.environ.get("WECOM_ORCA_BOT", "").strip() or None,
                    )
                ],
            )
        return WeComConfig()

    inbox_override = wecom_raw.get("inbox_dir")
    inbox_dir = Path(str(inbox_override)).expanduser() if inbox_override else None
    bots = _load_wecom_bots(wecom_raw)
    if not bots:
        env_bot_id = os.environ.get("WECOM_BOT_ID", "").strip()
        env_secret = os.environ.get("WECOM_SECRET", "").strip()
        if env_bot_id and env_secret:
            name = os.environ.get("WECOM_BOT_NAME", "").strip() or "default"
            bots = [
                WeComBotConfig(
                    name=name,
                    bot_id=env_bot_id,
                    secret=env_secret,
                    orca_bot=os.environ.get("WECOM_ORCA_BOT", "").strip() or None,
                )
            ]

    return WeComConfig(
        enabled=bool(wecom_raw.get("enabled", True if bots else False)),
        bots=bots,
        ws_url=str(wecom_raw.get("ws_url") or DEFAULT_WECOM_WS_URL).strip() or DEFAULT_WECOM_WS_URL,
        heartbeat_interval_sec=max(1.0, float(wecom_raw.get("heartbeat_interval_sec", 30.0))),
        reconnect_base_delay_sec=max(0.1, float(wecom_raw.get("reconnect_base_delay_sec", 2.0))),
        reconnect_max_delay_sec=max(0.1, float(wecom_raw.get("reconnect_max_delay_sec", 60.0))),
        connect_timeout_sec=max(1.0, float(wecom_raw.get("connect_timeout_sec", 10.0))),
        recv_timeout_sec=max(0.05, float(wecom_raw.get("recv_timeout_sec", 1.0))),
        text_chunk_limit=max(200, int(wecom_raw.get("text_chunk_limit", 2000))),
        max_concurrent_tasks=max(1, int(wecom_raw.get("max_concurrent_tasks", 4))),
        max_sends_per_minute=max(0, int(wecom_raw.get("max_sends_per_minute", 25))),
        send_ack=bool(wecom_raw.get("send_ack", True)),
        ack_message=str(wecom_raw.get("ack_message") or "已收到，正在处理…"),
        inbox_dir=inbox_dir,
        http_api_enabled=bool(wecom_raw.get("http_api_enabled", True)),
    )


def _wecom_to_toml(wecom: WeComConfig) -> dict:
    out: dict = {
        "enabled": wecom.enabled,
        "ws_url": wecom.ws_url,
        "heartbeat_interval_sec": wecom.heartbeat_interval_sec,
        "reconnect_base_delay_sec": wecom.reconnect_base_delay_sec,
        "reconnect_max_delay_sec": wecom.reconnect_max_delay_sec,
        "connect_timeout_sec": wecom.connect_timeout_sec,
        "recv_timeout_sec": wecom.recv_timeout_sec,
        "text_chunk_limit": wecom.text_chunk_limit,
        "max_concurrent_tasks": wecom.max_concurrent_tasks,
        "max_sends_per_minute": wecom.max_sends_per_minute,
        "send_ack": wecom.send_ack,
        "ack_message": wecom.ack_message,
        "http_api_enabled": wecom.http_api_enabled,
    }
    if wecom.inbox_dir is not None:
        out["inbox_dir"] = str(wecom.inbox_dir)
    bots_out: list[dict] = []
    for bot in wecom.bots:
        entry: dict = {
            "name": bot.name,
            "bot_id": bot.bot_id,
            "agent": bot.agent,
            "enable": bot.enable,
        }
        if bot.secret:
            entry["secret"] = bot.secret
        if bot.secret_env:
            entry["secret_env"] = bot.secret_env
        if bot.bot_id_env:
            entry["bot_id_env"] = bot.bot_id_env
        if bot.orca_bot:
            entry["orca_bot"] = bot.orca_bot
        if bot.route:
            entry["route"] = bot.route
        if bot.mention_names:
            entry["mention_names"] = list(bot.mention_names)
        if bot.allow_users:
            entry["allow_users"] = list(bot.allow_users)
        if bot.ack_message:
            entry["ack_message"] = bot.ack_message
        if bot.welcome_message:
            entry["welcome_message"] = bot.welcome_message
        if bot.user_routes:
            entry["user_routes"] = [
                {
                    "userid": ur.userid,
                    **({"orca_bot": ur.orca_bot} if ur.orca_bot else {}),
                    **({"route": ur.route} if ur.route else {}),
                    **({"agent": ur.agent} if ur.agent else {}),
                }
                for ur in bot.user_routes
            ]
        bots_out.append(entry)
    if bots_out:
        out["bots"] = bots_out
    return out


@dataclass
class FeishuUserRouteConfig:
    """Per-sender routing override inside one Feishu bot.

    ``userid`` may hold an open_id (``ou_...``), user_id, union_id, or any
    configured sender identifier; matching checks every sender ID from the event.
    """

    userid: str
    orca_bot: str | None = None
    route: str | None = None
    agent: str | None = None


@dataclass
class FeishuBotConfig:
    name: str
    app_id: str = ""
    app_secret: str = field(default="", repr=False)
    app_secret_env: str | None = None
    app_id_env: str | None = None
    bot_open_id: str = ""
    orca_bot: str | None = None
    route: str | None = None
    agent: str = "claude"
    enable: bool = True
    mention_names: list[str] = field(default_factory=list)
    allow_users: list[str] = field(default_factory=list)
    ack_message: str | None = None
    welcome_message: str | None = None
    user_routes: list[FeishuUserRouteConfig] = field(default_factory=list)

    def resolve_app_id(self) -> str:
        if self.app_id.strip():
            return self.app_id.strip()
        if self.app_id_env:
            return os.environ.get(self.app_id_env, "").strip()
        specific = (
            os.environ.get(f"FEISHU_APP_ID_{_env_slug(self.name)}", "").strip()
            or os.environ.get(f"FEISHU_BOT_ID_{_env_slug(self.name)}", "").strip()
        )
        return specific or os.environ.get("FEISHU_APP_ID", "").strip() or os.environ.get("FEISHU_BOT_ID", "").strip()

    def resolve_app_secret(self) -> str:
        if self.app_secret.strip():
            return self.app_secret.strip()
        if self.app_secret_env:
            return os.environ.get(self.app_secret_env, "").strip()
        slug = _env_slug(self.name)
        specific = (
            os.environ.get(f"FEISHU_APP_SECRET_{slug}", "").strip()
            or os.environ.get(f"FEISHU_SECRET_{slug}", "").strip()
        )
        return (
            specific
            or os.environ.get("FEISHU_APP_SECRET", "").strip()
            or os.environ.get("FEISHU_SECRET", "").strip()
        )

    # Backwards-friendly alias used by callers that expect ``secret_env``.
    @property
    def secret_env(self) -> str | None:
        return self.app_secret_env

    def secret_source(self) -> str:
        """Describe where the secret comes from without ever returning its value."""
        if self.app_secret.strip():
            return "config"
        if self.app_secret_env:
            return f"env:{self.app_secret_env}"
        slug = _env_slug(self.name)
        if os.environ.get(f"FEISHU_APP_SECRET_{slug}", "").strip():
            return f"env:FEISHU_APP_SECRET_{slug}"
        if os.environ.get(f"FEISHU_SECRET_{slug}", "").strip():
            return f"env:FEISHU_SECRET_{slug}"
        if os.environ.get("FEISHU_APP_SECRET", "").strip():
            return "env:FEISHU_APP_SECRET"
        return "env:FEISHU_SECRET"

    def find_user_route(self, identifiers: str | list[str] | tuple[str, ...]) -> FeishuUserRouteConfig | None:
        if isinstance(identifiers, str):
            ids = [identifiers]
        else:
            ids = list(identifiers)
        cleaned = [str(i or "").strip() for i in ids if str(i or "").strip()]
        if not cleaned:
            return None
        for mapping in self.user_routes:
            if mapping.userid in cleaned:
                return mapping
        lower = {i.lower() for i in cleaned}
        for mapping in self.user_routes:
            if mapping.userid.lower() in lower:
                return mapping
        return None

    def is_user_allowed(self, identifiers: str | list[str] | tuple[str, ...]) -> bool:
        if isinstance(identifiers, str):
            ids = [identifiers]
        else:
            ids = list(identifiers)
        cleaned = [str(i or "").strip() for i in ids if str(i or "").strip()]
        if not cleaned:
            return False
        if not self.allow_users:
            return True
        allowed = {u.strip() for u in self.allow_users if u and u.strip()}
        allowed_lower = {u.lower() for u in allowed}
        return any(i in allowed or i.lower() in allowed_lower for i in cleaned)


@dataclass
class FeishuConfig:
    enabled: bool = False
    bots: list[FeishuBotConfig] = field(default_factory=list)
    base_url: str = DEFAULT_FEISHU_BASE_URL
    heartbeat_interval_sec: float = 30.0
    reconnect_base_delay_sec: float = 2.0
    reconnect_max_delay_sec: float = 60.0
    connect_timeout_sec: float = 10.0
    recv_timeout_sec: float = 1.0
    request_timeout_sec: float = 15.0
    text_chunk_limit: int = 2000
    max_concurrent_tasks: int = 4
    max_sends_per_minute: int = 0
    send_ack: bool = True
    ack_message: str = "已收到，正在处理…"
    inbox_dir: Path | None = None
    http_api_enabled: bool = True

    def enabled_bots(self) -> list[FeishuBotConfig]:
        return [b for b in self.bots if b.enable]


def _parse_feishu_user_routes(raw: object) -> list[FeishuUserRouteConfig]:
    def _from_item(uid: str, item: dict) -> FeishuUserRouteConfig | None:
        uid = (uid or "").strip()
        if not uid:
            return None
        return FeishuUserRouteConfig(
            userid=uid,
            orca_bot=(str(item.get("orca_bot")).strip() if item.get("orca_bot") else None),
            route=(str(item.get("route")).strip() if item.get("route") else None),
            agent=(str(item.get("agent")).strip() if item.get("agent") else None),
        )

    def _uid_from_item(item: dict) -> str:
        for key in ("open_id", "openid", "userid", "user_id", "union_id"):
            val = item.get(key)
            if val and str(val).strip():
                return str(val).strip()
        return ""

    mappings: list[FeishuUserRouteConfig] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            mapping = _from_item(_uid_from_item(item), item)
            if mapping is not None:
                mappings.append(mapping)
    elif isinstance(raw, dict):
        for uid_raw, val in raw.items():
            uid = str(uid_raw).strip()
            if isinstance(val, str):
                mapping = _from_item(uid, {"orca_bot": val})
            elif isinstance(val, dict):
                mapping = _from_item(uid, val)
            else:
                mapping = None
            if mapping is not None:
                mappings.append(mapping)
    return mappings


def _load_feishu_bots(feishu_raw: dict) -> list[FeishuBotConfig]:
    bots: list[FeishuBotConfig] = []
    bots_raw = feishu_raw.get("bots") or []
    if isinstance(bots_raw, list):
        for idx, item in enumerate(bots_raw):
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip() or f"bot{idx + 1}"
            secret_env_raw = item.get("app_secret_env") or item.get("secret_env")
            bots.append(
                FeishuBotConfig(
                    name=name,
                    app_id=str(item.get("app_id") or "").strip(),
                    app_secret=str(item.get("app_secret") or item.get("secret") or ""),
                    app_secret_env=(str(secret_env_raw).strip() if secret_env_raw else None),
                    app_id_env=(str(item.get("app_id_env")).strip() if item.get("app_id_env") else None),
                    bot_open_id=str(item.get("bot_open_id") or item.get("open_id") or "").strip(),
                    orca_bot=(str(item.get("orca_bot")).strip() if item.get("orca_bot") else None),
                    route=(str(item.get("route")).strip() if item.get("route") else None),
                    agent=str(item.get("agent") or "claude"),
                    enable=bool(item.get("enable", True)),
                    mention_names=[str(x).strip() for x in item.get("mention_names", []) if str(x).strip()],
                    allow_users=[str(x).strip() for x in item.get("allow_users", []) if str(x).strip()],
                    ack_message=(str(item.get("ack_message")) if item.get("ack_message") else None),
                    welcome_message=(str(item.get("welcome_message")) if item.get("welcome_message") else None),
                    user_routes=_parse_feishu_user_routes(item.get("user_routes") or item.get("users")),
                )
            )
    return bots


def _env_feishu_bot() -> FeishuBotConfig | None:
    app_id = os.environ.get("FEISHU_APP_ID", "").strip() or os.environ.get("FEISHU_BOT_ID", "").strip()
    secret = os.environ.get("FEISHU_APP_SECRET", "").strip() or os.environ.get("FEISHU_SECRET", "").strip()
    if not (app_id and secret):
        return None
    name = os.environ.get("FEISHU_BOT_NAME", "").strip() or "default"
    return FeishuBotConfig(
        name=name,
        app_id=app_id,
        app_secret=secret,
        orca_bot=os.environ.get("FEISHU_ORCA_BOT", "").strip() or None,
        mention_names=[
            x.strip() for x in os.environ.get("FEISHU_MENTION_NAMES", "").split(",") if x.strip()
        ],
    )


def _load_feishu_config(feishu_raw: dict | None) -> FeishuConfig:
    if not isinstance(feishu_raw, dict):
        env_bot = _env_feishu_bot()
        if env_bot is not None:
            return FeishuConfig(enabled=True, bots=[env_bot])
        return FeishuConfig()

    inbox_override = feishu_raw.get("inbox_dir")
    inbox_dir = Path(str(inbox_override)).expanduser() if inbox_override else None
    bots = _load_feishu_bots(feishu_raw)
    if not bots:
        env_bot = _env_feishu_bot()
        if env_bot is not None:
            bots = [env_bot]

    base_url = str(feishu_raw.get("base_url") or DEFAULT_FEISHU_BASE_URL).strip() or DEFAULT_FEISHU_BASE_URL
    return FeishuConfig(
        enabled=bool(feishu_raw.get("enabled", True if bots else False)),
        bots=bots,
        base_url=base_url.rstrip("/"),
        heartbeat_interval_sec=max(1.0, float(feishu_raw.get("heartbeat_interval_sec", 30.0))),
        reconnect_base_delay_sec=max(0.1, float(feishu_raw.get("reconnect_base_delay_sec", 2.0))),
        reconnect_max_delay_sec=max(0.1, float(feishu_raw.get("reconnect_max_delay_sec", 60.0))),
        connect_timeout_sec=max(1.0, float(feishu_raw.get("connect_timeout_sec", 10.0))),
        recv_timeout_sec=max(0.05, float(feishu_raw.get("recv_timeout_sec", 1.0))),
        request_timeout_sec=max(1.0, float(feishu_raw.get("request_timeout_sec", 15.0))),
        text_chunk_limit=max(200, int(feishu_raw.get("text_chunk_limit", 2000))),
        max_concurrent_tasks=max(1, int(feishu_raw.get("max_concurrent_tasks", 4))),
        max_sends_per_minute=max(0, int(feishu_raw.get("max_sends_per_minute", 0))),
        send_ack=bool(feishu_raw.get("send_ack", True)),
        ack_message=str(feishu_raw.get("ack_message") or "已收到，正在处理…"),
        inbox_dir=inbox_dir,
        http_api_enabled=bool(feishu_raw.get("http_api_enabled", True)),
    )


def _feishu_to_toml(feishu: FeishuConfig) -> dict:
    out: dict = {
        "enabled": feishu.enabled,
        "base_url": feishu.base_url,
        "heartbeat_interval_sec": feishu.heartbeat_interval_sec,
        "reconnect_base_delay_sec": feishu.reconnect_base_delay_sec,
        "reconnect_max_delay_sec": feishu.reconnect_max_delay_sec,
        "connect_timeout_sec": feishu.connect_timeout_sec,
        "recv_timeout_sec": feishu.recv_timeout_sec,
        "request_timeout_sec": feishu.request_timeout_sec,
        "text_chunk_limit": feishu.text_chunk_limit,
        "max_concurrent_tasks": feishu.max_concurrent_tasks,
        "max_sends_per_minute": feishu.max_sends_per_minute,
        "send_ack": feishu.send_ack,
        "ack_message": feishu.ack_message,
        "http_api_enabled": feishu.http_api_enabled,
    }
    if feishu.inbox_dir is not None:
        out["inbox_dir"] = str(feishu.inbox_dir)
    bots_out: list[dict] = []
    for bot in feishu.bots:
        entry: dict = {
            "name": bot.name,
            "app_id": bot.app_id,
            "agent": bot.agent,
            "enable": bot.enable,
        }
        if bot.app_secret:
            entry["app_secret"] = bot.app_secret
        if bot.app_secret_env:
            entry["app_secret_env"] = bot.app_secret_env
        if bot.app_id_env:
            entry["app_id_env"] = bot.app_id_env
        if bot.bot_open_id:
            entry["bot_open_id"] = bot.bot_open_id
        if bot.orca_bot:
            entry["orca_bot"] = bot.orca_bot
        if bot.route:
            entry["route"] = bot.route
        if bot.mention_names:
            entry["mention_names"] = list(bot.mention_names)
        if bot.allow_users:
            entry["allow_users"] = list(bot.allow_users)
        if bot.ack_message:
            entry["ack_message"] = bot.ack_message
        if bot.welcome_message:
            entry["welcome_message"] = bot.welcome_message
        if bot.user_routes:
            entry["user_routes"] = [
                {
                    "userid": ur.userid,
                    **({"orca_bot": ur.orca_bot} if ur.orca_bot else {}),
                    **({"route": ur.route} if ur.route else {}),
                    **({"agent": ur.agent} if ur.agent else {}),
                }
                for ur in bot.user_routes
            ]
        bots_out.append(entry)
    if bots_out:
        out["bots"] = bots_out
    return out


@dataclass
class HttpApiConfig:
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 8789
    bearer_token: str = field(default_factory=lambda: secrets.token_urlsafe(24))


@dataclass
class PollConfig:
    long_poll_timeout_ms: int = 35_000
    wait_timeout_sec: int = 600
    text_chunk_limit: int = 2000
    send_ack: bool = True


@dataclass
class RouteConfig:
    name: str
    target_type: Literal["bot", "worktree"]
    prefixes: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    bot_name: str | None = None
    session_id: str | None = None
    worktree_selector: str | None = None
    repo_path: str | None = None
    agent: str = "claude"
    ack_message: str | None = None
    description: str = ""
    system_hint: str | None = None


@dataclass
class BridgeConfig:
    allow_from: list[str]
    inbox_dir: Path
    http_api: HttpApiConfig
    poll: PollConfig
    routes: dict[str, RouteConfig]
    default_route: str = "default"
    route_tag: str | None = None
    wecom: WeComConfig = field(default_factory=WeComConfig)
    feishu: FeishuConfig = field(default_factory=FeishuConfig)

    def is_user_allowed(self, user_id: str) -> bool:
        """Fail-closed allowlist check."""
        uid = (user_id or "").strip()
        if not uid or not self.allow_from:
            return False
        return uid in self.allow_from

    def to_toml_dict(self) -> dict:
        routes_dict: dict[str, dict] = {}
        for name, route in self.routes.items():
            entry: dict = {
                "target_type": route.target_type,
                "prefixes": list(route.prefixes),
                "keywords": list(route.keywords),
                "agent": route.agent,
            }
            if route.bot_name:
                entry["bot_name"] = route.bot_name
            if route.session_id:
                entry["session_id"] = route.session_id
            if route.worktree_selector:
                entry["worktree_selector"] = route.worktree_selector
            if route.repo_path:
                entry["repo_path"] = route.repo_path
            if route.ack_message:
                entry["ack_message"] = route.ack_message
            if route.description:
                entry["description"] = route.description
            if route.system_hint:
                entry["system_hint"] = route.system_hint
            routes_dict[name] = entry

        out: dict = {
            "allow_from": list(self.allow_from),
            "inbox_dir": str(self.inbox_dir),
            "default_route": self.default_route,
            "http_api": {
                "enabled": self.http_api.enabled,
                "host": self.http_api.host,
                "port": self.http_api.port,
                "bearer_token": self.http_api.bearer_token,
            },
            "poll": {
                "long_poll_timeout_ms": self.poll.long_poll_timeout_ms,
                "wait_timeout_sec": self.poll.wait_timeout_sec,
                "text_chunk_limit": self.poll.text_chunk_limit,
                "send_ack": self.poll.send_ack,
            },
            "routes": routes_dict,
        }
        if self.wecom.enabled or self.wecom.bots:
            out["wecom"] = _wecom_to_toml(self.wecom)
        if self.feishu.enabled or self.feishu.bots:
            out["feishu"] = _feishu_to_toml(self.feishu)
        if self.route_tag:
            out["route_tag"] = self.route_tag
        return out


def default_routes() -> dict[str, RouteConfig]:
    return {
        "default": RouteConfig(
            name="default",
            target_type="bot",
            prefixes=["/assistant", "/personal", "@assistant"],
            keywords=[],
            bot_name="assistant",
            agent="claude",
            ack_message="已收到，正在转给 assistant 处理…",
            description="默认路由到 assistant（默认入口）",
        ),
        "work": RouteConfig(
            name="work",
            target_type="bot",
            prefixes=["/work", "@work"],
            keywords=[],
            bot_name="work",
            agent="antigravity",
            ack_message="已收到，正在转给 work 处理…",
            description="工作项目路由（work）",
        ),
        "strategy": RouteConfig(
            name="strategy",
            target_type="worktree",
            prefixes=["@strategy", "/strategy"],
            keywords=[],
            worktree_selector=f"path:{DEFAULT_STRATEGY_PATH}",
            repo_path=DEFAULT_STRATEGY_PATH,
            agent="claude",
            ack_message="已收到，正在转给 strategy 处理…",
            description="调研资料归档与策略分析（strategy）",
        ),
    }


def create_default_config(data_dir: Path | None = None) -> BridgeConfig:
    ddir = data_dir or get_data_dir()
    return BridgeConfig(
        allow_from=[],
        inbox_dir=ddir / "inbox",
        http_api=HttpApiConfig(),
        poll=PollConfig(),
        routes=default_routes(),
        default_route="default",
    )


def save_config(config: BridgeConfig, path: Path | None = None) -> Path:
    target = path or get_config_path()
    _atomic_write_private(target, tomli_w.dumps(config.to_toml_dict()), mode=0o600)
    return target


def load_or_init_config(
    config_path: Path | None = None,
    data_dir: Path | None = None,
) -> BridgeConfig:
    target = config_path or get_config_path()
    ddir = data_dir or get_data_dir()
    if not target.exists():
        cfg = create_default_config(data_dir=ddir)
        cfg.inbox_dir.mkdir(parents=True, exist_ok=True)
        save_config(cfg, target)
        return cfg

    raw = tomllib.loads(target.read_text(encoding="utf-8"))
    http_raw = raw.get("http_api", {})
    poll_raw = raw.get("poll", {})
    routes_raw = raw.get("routes", {})

    routes: dict[str, RouteConfig] = {}
    if routes_raw:
        for name, r in routes_raw.items():
            routes[name] = RouteConfig(
                name=name,
                target_type=r.get("target_type", "bot"),
                prefixes=[str(p) for p in r.get("prefixes", [])],
                keywords=[str(k) for k in r.get("keywords", [])],
                bot_name=r.get("bot_name"),
                session_id=r.get("session_id"),
                worktree_selector=r.get("worktree_selector"),
                repo_path=r.get("repo_path"),
                agent=str(r.get("agent") or "claude"),
                ack_message=r.get("ack_message"),
                description=str(r.get("description") or ""),
                system_hint=r.get("system_hint"),
            )
    else:
        routes = default_routes()

    bearer = str(http_raw.get("bearer_token") or "").strip()
    changed = False
    if not bearer:
        bearer = secrets.token_urlsafe(24)
        changed = True

    inbox_dir = Path(str(raw.get("inbox_dir") or (ddir / "inbox"))).expanduser()
    inbox_dir.mkdir(parents=True, exist_ok=True)

    cfg = BridgeConfig(
        allow_from=[str(x).strip() for x in raw.get("allow_from", []) if str(x).strip()],
        inbox_dir=inbox_dir,
        http_api=HttpApiConfig(
            enabled=bool(http_raw.get("enabled", True)),
            host=str(http_raw.get("host", "127.0.0.1")),
            port=int(http_raw.get("port", 8789)),
            bearer_token=bearer,
        ),
        poll=PollConfig(
            long_poll_timeout_ms=int(poll_raw.get("long_poll_timeout_ms", 35_000)),
            wait_timeout_sec=min(600, max(1, int(poll_raw.get("wait_timeout_sec", 600)))),
            text_chunk_limit=max(200, int(poll_raw.get("text_chunk_limit", 2000))),
            send_ack=bool(poll_raw.get("send_ack", True)),
        ),
        routes=routes,
        default_route=str(raw.get("default_route") or "default"),
        route_tag=raw.get("route_tag") or None,
        wecom=_load_wecom_config(raw.get("wecom") if isinstance(raw.get("wecom"), dict) else None),
        feishu=_load_feishu_config(raw.get("feishu") if isinstance(raw.get("feishu"), dict) else None),
    )
    if changed:
        save_config(cfg, target)
    return cfg


def seed_allow_from_if_empty(
    ilink_user_id: str,
    config_path: Path | None = None,
    data_dir: Path | None = None,
) -> tuple[BridgeConfig, bool]:
    """Seed allow_from with the scanning user's ilink_user_id if allow_from is empty."""
    cfg = load_or_init_config(config_path=config_path, data_dir=data_dir)
    uid = (ilink_user_id or "").strip()
    if uid and not cfg.allow_from:
        cfg.allow_from = [uid]
        save_config(cfg, config_path)
        return cfg, True
    return cfg, False
