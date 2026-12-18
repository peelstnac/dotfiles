"""Pluggable multi-CLI agent backends (cursor, claude, codex, agy, mock)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from typing import Any
import uuid

VALID_BACKENDS: tuple[str, ...] = ("cursor", "claude", "codex", "agy", "mock")

_SESSION_KEYS: dict[str, tuple[str, ...]] = {
    "cursor": ("session_id", "chat_id"),
    "claude": ("session_id",),
    "codex": ("thread_id", "session_id"),
    "agy": ("conversation_id", "session_id"),
    "mock": ("session_id", "chat_id", "thread_id", "conversation_id"),
}

_NESTED_CONTAINERS: tuple[str, ...] = ("result", "data", "thread", "session", "conversation")


@dataclass(frozen=True)
class TurnCommand:
    """Resolved argv, cwd, and optional stdin payload for one headless turn."""

    argv: list[str]
    cwd: str
    stdin_text: str | None = None


def validate_backend(name: str) -> str:
    """Normalize and validate a backend name."""
    norm = (name or "").strip().lower()
    if norm not in VALID_BACKENDS:
        allowed = ", ".join(VALID_BACKENDS)
        raise ValueError(f"Unknown backend {name!r}; expected one of: {allowed}")
    return norm


def default_backend() -> str:
    """Return default backend from SWARM_BACKEND or 'cursor'."""
    env = os.environ.get("SWARM_BACKEND", "").strip().lower()
    return validate_backend(env) if env else "cursor"


def resolve_binary(backend: str) -> str:
    """Resolve CLI binary for backend using env overrides then PATH."""
    b = validate_backend(backend)
    if b == "cursor":
        for var in ("SWARM_CURSOR_CMD", "SWARM_AGENT_CMD"):
            val = os.environ.get(var, "").strip()
            if val:
                return val
        for cand in ("cursor-agent", "agent"):
            found = shutil.which(cand)
            if found:
                return cand
        return "cursor-agent"
    if b == "claude":
        return os.environ.get("SWARM_CLAUDE_CMD", "").strip() or "claude"
    if b == "codex":
        return os.environ.get("SWARM_CODEX_CMD", "").strip() or "codex"
    if b == "agy":
        return os.environ.get("SWARM_AGY_CMD", "").strip() or "agy"
    return os.environ.get("SWARM_MOCK_CMD", "").strip()


def _find_key(obj: Any, keys: tuple[str, ...]) -> str | None:
    if not isinstance(obj, dict):
        return None
    for key in keys:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for nested_key in _NESTED_CONTAINERS:
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            for key in keys:
                val = nested.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
            nid = nested.get("id")
            if isinstance(nid, str) and nid.strip() and nested_key in ("thread", "session", "conversation"):
                return nid.strip()
    return None


def extract_session_id(backend: str, stdout: str) -> str | None:
    """Parse chat/session/thread/conversation ID from JSON or JSONL stdout."""
    b = validate_backend(backend)
    keys = _SESSION_KEYS[b]
    raw = (stdout or "").strip()
    if not raw:
        return None

    try:
        parsed = json.loads(raw)
        found = _find_key(parsed, keys)
        if found:
            return found
    except json.JSONDecodeError:
        pass

    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        found = _find_key(parsed, keys)
        if found:
            return found
    return None


def allocate_chat_id(backend: str, worktree: str | Path) -> str:
    """Pre-allocate a chat/session ID before turn 1 when supported by backend."""
    b = validate_backend(backend)
    if b == "claude":
        return str(uuid.uuid4())
    if b == "mock":
        return f"mock-{uuid.uuid4().hex[:8]}"
    if b == "cursor":
        bin_cmd = resolve_binary("cursor")
        try:
            proc = subprocess.run(
                [bin_cmd, "create-chat"],
                cwd=str(worktree),
                text=True,
                capture_output=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        if proc.returncode != 0:
            return ""
        out = (proc.stdout or "").strip()
        if not out:
            return ""
        parsed = extract_session_id("cursor", out)
        if parsed:
            return parsed
        # Plain single-token chat ID printed directly by `create-chat`.
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        if lines and len(lines[-1].split()) == 1:
            return lines[-1]
        return ""
    return ""


def build_turn_command(
    backend: str,
    *,
    worktree: str | Path,
    swarm_dir: str | Path,
    prompt: str,
    chat_id: str = "",
    model: str = "",
    session_started: bool = False,
) -> TurnCommand:
    """Build exact argv/cwd/stdin for one headless turn (always shell=False)."""
    b = validate_backend(backend)
    wt = str(worktree)
    sdir = str(swarm_dir)
    bin_cmd = resolve_binary(b)

    if b == "cursor":
        argv = [
            bin_cmd,
            "-p",
            "--force",
            "--trust",
            "--approve-mcps",
            "--workspace",
            wt,
            "--add-dir",
            sdir,
            "--output-format",
            "json",
        ]
        if chat_id:
            argv.extend(["--resume", chat_id])
        if model:
            argv.extend(["--model", model])
        argv.extend(["--", prompt])
        return TurnCommand(argv=argv, cwd=wt, stdin_text=None)

    if b == "claude":
        cid = chat_id or str(uuid.uuid4())
        argv = [
            bin_cmd,
            "-p",
            "--dangerously-skip-permissions",
            "--output-format",
            "json",
            "--add-dir",
            sdir,
            "--resume" if session_started else "--session-id",
            cid,
        ]
        if model:
            argv.extend(["--model", model])
        argv.extend(["--", prompt])
        return TurnCommand(argv=argv, cwd=wt, stdin_text=None)

    if b == "codex":
        if not chat_id:
            argv = [
                bin_cmd,
                "exec",
                "--dangerously-bypass-approvals-and-sandbox",
                "--trust",
                "--skip-git-repo-check",
                "-C",
                wt,
                "--add-dir",
                sdir,
                "--json",
            ]
            if model:
                argv.extend(["-m", model])
            argv.append("-")
        else:
            argv = [
                bin_cmd,
                "exec",
                "resume",
                "--dangerously-bypass-approvals-and-sandbox",
                "--trust",
                "--skip-git-repo-check",
                "--json",
            ]
            if model:
                argv.extend(["-m", model])
            argv.extend([chat_id, "-"])
        return TurnCommand(argv=argv, cwd=wt, stdin_text=prompt)

    if b == "agy":
        argv = [
            bin_cmd,
            "--dangerously-skip-permissions",
            "--output-format",
            "json",
            "--add-dir",
            sdir,
        ]
        if chat_id:
            argv.extend(["--resume", chat_id])
        if model:
            argv.extend(["--model", model])
        argv.append(f"-p={prompt}")
        return TurnCommand(argv=argv, cwd=wt, stdin_text=None)

    # mock backend
    cid = chat_id or f"mock-{uuid.uuid4().hex[:8]}"
    if bin_cmd:
        argv = [sys.executable, bin_cmd] if bin_cmd.endswith(".py") else [bin_cmd]
        argv.extend(["--chat-id", cid, "--model", model])
    else:
        argv = [sys.executable, "-m", "swarm_cli.backends", "--mock-turn", "--chat-id", cid, "--model", model]
    return TurnCommand(argv=argv, cwd=wt, stdin_text=prompt)


def takeover_command(backend: str, worktree: str | Path, chat_id: str) -> str:
    """Return safe post-stop interactive resume command for a stopped agent."""
    b = validate_backend(backend)
    wt = shlex.quote(str(worktree))
    cid = shlex.quote(chat_id)
    bin_cmd = shlex.quote(resolve_binary(b) or b)

    if b == "cursor":
        return f"{bin_cmd} --workspace {wt} --resume {cid}"
    if b == "claude":
        return f"cd {wt} && {bin_cmd} --resume {cid}"
    if b == "codex":
        return f"cd {wt} && {bin_cmd} resume {cid}"
    if b == "agy":
        return f"cd {wt} && {bin_cmd} --resume {cid}"
    return f"cd {wt} && mock --resume {cid}"


def _run_default_mock_turn(argv: list[str]) -> int:
    """Minimal built-in mock turn handler when SWARM_MOCK_CMD is unset."""
    chat_id = "mock-session"
    for i, tok in enumerate(argv):
        if tok == "--chat-id" and i + 1 < len(argv):
            chat_id = argv[i + 1]
    _ = sys.stdin.read()
    agent = os.environ.get("SWARM_AGENT", "")
    swarm_dir = os.environ.get("SWARM_DIR", "")
    if agent == "orchestrator" and swarm_dir:
        report = Path(swarm_dir) / "report.md"
        if not report.exists():
            report.write_text("# Swarm Report\n\nCompleted mock run.\n", encoding="utf-8")
    print(json.dumps({"session_id": chat_id, "agent": agent, "ok": True}))
    return 0


if __name__ == "__main__":
    if "--mock-turn" in sys.argv:
        raise SystemExit(_run_default_mock_turn(sys.argv[1:]))
