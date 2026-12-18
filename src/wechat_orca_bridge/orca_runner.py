"""Orca CLI wrapper for resolving bot chats, launching workspace sessions, sending, waiting, and reading replies."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass
from typing import Any, Callable

from .config import RouteConfig
from .state import StateStore

logger = logging.getLogger(__name__)

_MSG_ID_LINE_RE = re.compile(r"^- 消息 ID:\s*(\S+)\s*$", re.MULTILINE)


class OrcaRunnerError(Exception):
    """Raised when an Orca CLI operation fails."""


def normalize_session_id(session_id: str) -> str:
    raw = session_id.strip()
    if not raw:
        raise ValueError("session_id cannot be empty")
    if raw.startswith("orca_session_id:"):
        return raw
    return f"orca_session_id:{raw}"


def strip_session_prefix(session_id: str) -> str:
    raw = session_id.strip()
    if raw.startswith("orca_session_id:"):
        return raw[len("orca_session_id:") :]
    return raw


def _extract_session_id_from_handle(raw: str) -> str:
    value = raw.strip()
    if value.startswith("orca_session_id:"):
        return value
    if value.startswith("structured-agent-session-"):
        rest = value[len("structured-agent-session-") :]
        return rest.split(":", 1)[0].strip()
    if value.startswith("agent-session:"):
        rest = value[len("agent-session:") :]
        return rest.split(":", 1)[0].strip()
    return value


def _extract_wait_outcome(result: dict[str, Any]) -> str:
    raw_outcome = result.get("outcome")
    if raw_outcome is None and isinstance(result.get("turn"), dict):
        raw_outcome = result["turn"].get("outcome")
    if isinstance(raw_outcome, dict):
        for key in ("status", "outcome", "kind", "result"):
            val = raw_outcome.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return ""
    return str(raw_outcome or "").strip()


@dataclass
class OrcaTurnResult:
    session_id: str
    request_id: str
    status: str  # "done" | "timed_out" | "error"
    reply_text: str = ""
    outcome: str = ""
    error_detail: str = ""


class OrcaRunner:
    """Executes Orca CLI commands and manages persistent route -> Orca session mappings."""

    def __init__(
        self,
        orca_bin: str | None = None,
        run_cmd: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self.orca_bin = orca_bin or os.environ.get("ORCA_CLI_COMMAND") or "orca"
        self._run_cmd = run_cmd or subprocess.run

    def _exec_json(self, args: list[str], *, allowed_returncodes: tuple[int, ...] = (0,)) -> tuple[int, dict[str, Any]]:
        cmd = [self.orca_bin, *args]
        logger.debug("Running Orca CLI: %s", cmd)
        proc = self._run_cmd(
            cmd,
            capture_output=True,
            text=True,
            check=False,
        )
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        payload: dict[str, Any] = {}
        if stdout:
            try:
                payload = json.loads(stdout)
            except json.JSONDecodeError as exc:
                if proc.returncode not in allowed_returncodes:
                    raise OrcaRunnerError(
                        f"Orca CLI failed (rc={proc.returncode}): {stderr or stdout}"
                    ) from exc
                raise OrcaRunnerError(f"Invalid JSON from Orca CLI ({cmd}): {stdout[:300]}") from exc

        if proc.returncode not in allowed_returncodes or (
            allowed_returncodes == (0,) and isinstance(payload, dict) and payload.get("ok") is False
        ):
            err = payload.get("error") if isinstance(payload, dict) else None
            msg = (
                err.get("message")
                if isinstance(err, dict) and err.get("message")
                else stderr or stdout or f"exit code {proc.returncode}"
            )
            raise OrcaRunnerError(f"Orca command failed ({' '.join(args[:3])}): {msg}")

        return proc.returncode, payload

    def list_bots(self) -> list[dict[str, Any]]:
        _, data = self._exec_json(["bot", "list", "--json"])
        result = data.get("result")
        if not isinstance(result, dict):
            return []
        return list(result.get("bots") or [])

    def get_bot_chats(self, bot_name: str) -> list[dict[str, Any]]:
        _, data = self._exec_json(["bot", "chats", "--bot", bot_name, "--json"])
        result = data.get("result")
        if not isinstance(result, dict):
            return []
        return list(result.get("chats") or [])

    def list_worktrees(self, repo_id: str | None = None) -> list[dict[str, Any]]:
        args = ["worktree", "list"]
        if repo_id:
            args.extend(["--repo", repo_id])
        args.append("--json")
        _, data = self._exec_json(args)
        result = data.get("result")
        if not isinstance(result, dict):
            return []
        return list(result.get("worktrees") or [])

    def resolve_bot_chat_session(self, bot_name: str, preferred_title: str | None = None) -> str:
        chats = self.get_bot_chats(bot_name)
        active = [c for c in chats if not c.get("closed")]
        if not active:
            raise OrcaRunnerError(f"Bot '{bot_name}' has no open chats.")

        if preferred_title:
            for c in active:
                if str(c.get("title") or "").strip().lower() == preferred_title.strip().lower():
                    return normalize_session_id(str(c["id"]))

        for c in active:
            if c.get("home") is True and c.get("homeOf") in (None, "owner"):
                return normalize_session_id(str(c["id"]))

        for c in active:
            if c.get("home") is True:
                return normalize_session_id(str(c["id"]))

        return normalize_session_id(str(active[0]["id"]))

    def launch_worktree_chat(self, agent: str, worktree_selector: str, prompt: str | None = None) -> str:
        args = [
            "agent",
            "launch",
            "--agent",
            agent,
            "--worktree",
            worktree_selector,
            "--surface",
            "chat",
            "--json",
        ]
        if prompt:
            args.extend(["--prompt", prompt])

        _, data = self._exec_json(args)
        result = data.get("result")
        if not isinstance(result, dict):
            result = {}
        launch = result.get("launch") if isinstance(result.get("launch"), dict) else {}
        outcome = (
            result.get("outcome")
            if isinstance(result.get("outcome"), dict)
            else launch.get("outcome")
            if isinstance(launch.get("outcome"), dict)
            else {}
        )
        receipt = (
            result.get("receipt")
            if isinstance(result.get("receipt"), dict)
            else launch.get("receipt")
            if isinstance(launch.get("receipt"), dict)
            else {}
        )

        raw_handle = outcome.get("handle") or result.get("handle")
        if outcome.get("kind") == "terminal" or (
            isinstance(raw_handle, str) and raw_handle.startswith("term_")
        ):
            raise OrcaRunnerError(
                f"Orca launched a terminal ({raw_handle}) instead of a chat for {worktree_selector}; "
                "ensure chat surface is supported for this agent."
            )

        raw_session = (
            outcome.get("sessionId")
            or outcome.get("session_id")
            or outcome.get("orcaSessionId")
            or outcome.get("orca_session_id")
            or receipt.get("orcaSessionId")
            or receipt.get("orca_session_id")
            or receipt.get("sessionId")
            or receipt.get("session_id")
            or result.get("orcaSessionId")
            or result.get("orca_session_id")
            or result.get("sessionId")
            or result.get("session_id")
            or raw_handle
        )
        if not raw_session or not isinstance(raw_session, str):
            raise OrcaRunnerError(f"Could not extract session ID from agent launch output: {data}")
        return normalize_session_id(_extract_session_id_from_handle(raw_session))

    def get_or_create_session(
        self,
        route: RouteConfig,
        wechat_user_id: str,
        state: StateStore,
    ) -> str:
        """Resolve or create an Orca chat session for (route, wechat_user_id)."""
        cached = state.get_route_session(route.name, wechat_user_id)
        if cached:
            return normalize_session_id(cached)

        if route.session_id:
            sid = normalize_session_id(route.session_id)
            state.set_route_session(route.name, wechat_user_id, sid)
            return sid

        if route.target_type == "bot":
            if not route.bot_name:
                raise OrcaRunnerError(f"Route '{route.name}' is target_type=bot but bot_name is missing.")
            sid = self.resolve_bot_chat_session(route.bot_name)
            state.set_route_session(route.name, wechat_user_id, sid)
            return sid

        if route.target_type == "worktree":
            selector = route.worktree_selector or (f"path:{route.repo_path}" if route.repo_path else None)
            if not selector:
                raise OrcaRunnerError(
                    f"Route '{route.name}' is target_type=worktree but worktree_selector/repo_path is missing."
                )
            sid = self.launch_worktree_chat(agent=route.agent, worktree_selector=selector)
            state.set_route_session(route.name, wechat_user_id, sid)
            return sid

        raise OrcaRunnerError(f"Unsupported route target_type: {route.target_type}")

    def send_chat_message(self, session_id: str, text: str) -> str:
        sid = normalize_session_id(session_id)
        _, data = self._exec_json(["agent", "send", sid, text, "--json"])
        result = data.get("result")
        if not isinstance(result, dict):
            result = {}
        if result.get("status") == "refused":
            code = result.get("code") or "refused"
            msg = result.get("message") or "agent refused message"
            raise OrcaRunnerError(f"orca agent send refused ({code}): {msg}")
        receipt = result.get("receipt") if isinstance(result.get("receipt"), dict) else {}
        mutation = result.get("mutation") if isinstance(result.get("mutation"), dict) else {}
        req_id = (
            result.get("requestId")
            or result.get("request_id")
            or receipt.get("requestId")
            or receipt.get("request_id")
            or mutation.get("requestId")
            or mutation.get("request_id")
            or data.get("requestId")
            or data.get("request_id")
        )
        if not req_id or not isinstance(req_id, str):
            raise OrcaRunnerError(f"orca agent send did not return requestId: {data}")
        return req_id

    def wait_for_turn(self, request_id: str, timeout_sec: int = 600) -> tuple[str, str, dict[str, Any]]:
        clamped = min(600, max(1, int(timeout_sec)))
        rc, data = self._exec_json(
            ["agent", "wait", request_id, "--timeout", str(clamped), "--json"],
            allowed_returncodes=(0, 1, 2),
        )
        result = data.get("result")
        if not isinstance(result, dict):
            result = {}
        status = str(result.get("status") or ("done" if rc == 0 else "timed_out" if rc == 2 else "error"))
        outcome = _extract_wait_outcome(result)
        if rc == 2 or status == "timed_out":
            return "timed_out", outcome, data
        if rc == 0 and status == "done":
            return "done", outcome, data
        return "error", outcome, data

    def read_chat_entries(self, session_id: str, limit: int = 50) -> list[dict[str, Any]]:
        sid = normalize_session_id(session_id)
        clamped_limit = min(100, max(1, int(limit)))
        _, data = self._exec_json(["agent", "read", sid, "--limit", str(clamped_limit), "--json"])
        result = data.get("result")
        if not isinstance(result, dict):
            return []
        return list(result.get("entries") or [])

    @staticmethod
    def _entry_matches_prompt(entry_text: str, prompt: str) -> bool:
        e = entry_text.strip()
        p = prompt.strip()
        if not e or not p:
            return False
        if e == p:
            return True
        msg_match = _MSG_ID_LINE_RE.search(p)
        if msg_match:
            marker = f"- 消息 ID: {msg_match.group(1)}"
            if marker in e:
                return True
        if len(p) >= 12 and (p[:80] in e or e.startswith(p[:40])):
            return True
        if len(e) >= 12 and e in p:
            return True
        return False

    @classmethod
    def extract_latest_assistant_reply(
        cls,
        entries: list[dict[str, Any]],
        *,
        prompt: str | None = None,
    ) -> str:
        """Extract assistant messages after the matching (or latest) user message."""
        matched_user_idx = -1
        if prompt and prompt.strip():
            for idx in range(len(entries) - 1, -1, -1):
                entry = entries[idx]
                if entry.get("kind") == "message" and entry.get("role") == "user":
                    if cls._entry_matches_prompt(str(entry.get("text") or ""), prompt):
                        matched_user_idx = idx
                        break

        if matched_user_idx >= 0:
            search_slice = []
            for entry in entries[matched_user_idx + 1 :]:
                if entry.get("kind") == "message" and entry.get("role") == "user":
                    break
                search_slice.append(entry)
        else:
            last_user_idx = -1
            for idx, entry in enumerate(entries):
                if entry.get("kind") == "message" and entry.get("role") == "user":
                    last_user_idx = idx
            search_slice = entries[last_user_idx + 1 :] if last_user_idx >= 0 else entries

        reply_parts: list[str] = []
        error_parts: list[str] = []
        for entry in search_slice:
            kind = entry.get("kind")
            if kind == "message" and entry.get("role") == "assistant":
                txt = str(entry.get("text") or "").strip()
                if txt:
                    reply_parts.append(txt)
            elif kind == "error":
                err_txt = str(entry.get("text") or "").strip()
                if err_txt:
                    error_parts.append(err_txt)

        if reply_parts:
            return "\n\n".join(reply_parts)
        if error_parts:
            return "\n\n".join(f"[Orca error] {t}" for t in error_parts)
        return ""

    def run_turn(
        self,
        route: RouteConfig,
        wechat_user_id: str,
        prompt: str,
        state: StateStore,
        *,
        wait_timeout_sec: int = 600,
    ) -> OrcaTurnResult:
        """Send a prompt to the route's Orca session, wait for completion, and read the reply."""
        session_id = self.get_or_create_session(route, wechat_user_id, state)
        try:
            request_id = self.send_chat_message(session_id, prompt)
        except OrcaRunnerError:
            # If a cached session was closed/reset/invalidated, clear and resolve/relaunch once
            if not route.session_id and state.get_route_session(route.name, wechat_user_id):
                state.clear_route_session(route.name, wechat_user_id)
                session_id = self.get_or_create_session(route, wechat_user_id, state)
                request_id = self.send_chat_message(session_id, prompt)
            else:
                raise

        status, outcome, wait_payload = self.wait_for_turn(request_id, timeout_sec=wait_timeout_sec)
        if status == "timed_out":
            return OrcaTurnResult(
                session_id=session_id,
                request_id=request_id,
                status="timed_out",
                outcome=outcome,
            )
        if status != "done":
            err = wait_payload.get("error") if isinstance(wait_payload.get("error"), dict) else {}
            res = wait_payload.get("result") if isinstance(wait_payload.get("result"), dict) else {}
            reason = str(res.get("reason") or "").strip()
            res_msg = str(res.get("message") or "").strip()
            res_status = str(res.get("status") or status).strip()
            if err.get("message"):
                detail = str(err["message"])
            elif res_msg:
                detail = f"{res_status} ({reason}): {res_msg}" if reason else f"{res_status}: {res_msg}"
            elif reason:
                detail = f"{res_status} ({reason})"
            else:
                detail = str(wait_payload.get("result") or "unknown wait error")
            return OrcaTurnResult(
                session_id=session_id,
                request_id=request_id,
                status="error",
                outcome=outcome,
                error_detail=detail,
            )

        entries = self.read_chat_entries(session_id, limit=50)
        reply_text = self.extract_latest_assistant_reply(entries, prompt=prompt)
        if not reply_text and outcome.lower() in {"error", "failed", "aborted", "cancelled", "refused"}:
            return OrcaTurnResult(
                session_id=session_id,
                request_id=request_id,
                status="error",
                outcome=outcome,
                error_detail=f"Orca turn ended with outcome={outcome}",
            )
        return OrcaTurnResult(
            session_id=session_id,
            request_id=request_id,
            status="done",
            outcome=outcome,
            reply_text=reply_text,
        )
