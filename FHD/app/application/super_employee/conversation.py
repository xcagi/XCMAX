"""Persist tool sessions and resume turns in the authorized CLI workspace."""

from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Any

from app.utils.operational_errors import RECOVERABLE_ERRORS

from .cli import cli_exception, require_cli_success
from .output import CliOutput
from .profiles import SuperEmployeeToolProfile
from .protocols import ConversationPorts

logger = logging.getLogger(__name__)


class ConversationSessions:
    def __init__(self, profile: SuperEmployeeToolProfile, ports: ConversationPorts) -> None:
        self._p, self._ports = profile, ports
        self._output = CliOutput(profile.tool_name)

    def session_store_path(self) -> Path:
        return self._ports.data_dir() / self._p.storage_subdir / "cli_sessions.json"

    def session_get(self, key: str) -> dict[str, Any]:
        try:
            data = json.loads(self.session_store_path().read_text(encoding="utf-8"))
            rec = data.get(key) if isinstance(data, dict) else None
            return rec if isinstance(rec, dict) else {}
        except RECOVERABLE_ERRORS:
            return {}

    def session_set(self, key: str, value: dict[str, Any]) -> None:
        p = self.session_store_path()
        try:
            data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
            if not isinstance(data, dict):
                data = {}
        except RECOVERABLE_ERRORS:
            data = {}
        data[key] = value
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except RECOVERABLE_ERRORS:
            logger.warning("写 session store 失败", exc_info=True)

    def session_key(self, context: dict[str, Any]) -> str:
        """会话键：手机端是单一 pinned 会话，按工具名即可隔离 claude/codex 各自一条续接会话。"""
        conv = str((context or {}).get("conversation_id") or "").strip()
        return f"{self._p.tool_name}:{conv}" if conv else self._p.tool_name

    def conversation_prompt(self, text: str, cwd: str, resuming: bool) -> str:
        if resuming:
            return text.strip()
        return f"你是 XCMAX 内的{self._p.employee_name}，像 Claude Code 一样在项目工作区里工作：可以读取/创建/修改文件、运行命令、用 git；用户让你改代码就直接动手，不要只解释。但普通对话直接回应即可、不要主动遍历整个项目（需要改代码时再读相关文件）；保持上下文连续，像和同事聊天那样自然。\n\n工作区：{cwd}\n\n用户：{text.strip()}"

    def conversation_perm(self) -> str:
        return (
            os.environ.get("DEVFLEET_CLAUDE_PERMISSION_MODE") or "acceptEdits"
        ).strip() or "acceptEdits"

    def conversation_cmd(
        self, cli_path: str, prompt: str, resume_session_id: str | None
    ) -> list[str]:
        cmd = [
            cli_path,
            "--print",
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-mode",
            self.conversation_perm(),
        ]
        if resume_session_id:
            cmd += ["--resume", resume_session_id]
        cmd.append(prompt)
        return self._ports.apply_scope(cmd)

    def run_conversation_turn(self, cli_path: str, text: str, context: dict[str, Any]) -> str:
        key = self.session_key(context)
        cwd = self._ports.workspace(context)
        rec = self._ports.get_session(key)
        session_id = str(rec.get("session_id") or "").strip()
        idle_timeout = self._ports.idle_timeout()
        hard_cap = self._ports.hard_cap()

        def _run(prompt: str, resume: str | None) -> tuple[int | None, str, str, str]:
            cmd = self.conversation_cmd(cli_path, prompt, resume)
            return self._ports.run_idle(cmd, cwd, idle_timeout, hard_cap)

        try:
            returncode, stdout, stderr, killed = _run(
                self.conversation_prompt(text, cwd, bool(session_id)), session_id or None
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raw = getattr(exc, "stdout", "") or ""
            stdout = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
            raise cli_exception(
                self._p.display_tool,
                exc,
                partial_text=self._output.parse_claude_stream_json(stdout),
                started=True,
            ) from exc
        body, new_sid = self._output.parse_stream_json_full(stdout)
        # A failed resume may already have effects. Never replay it as a fresh task.
        require_cli_success(self._p.display_tool, returncode, body, stderr, killed)
        if new_sid and new_sid != session_id:
            rec["session_id"] = new_sid
            self._ports.set_session(key, rec)
        return body
