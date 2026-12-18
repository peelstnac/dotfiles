"""Unit tests for swarm_cli.backends (all 4 CLIs + mock command/JSON/takeover)."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest

_SWARM_ROOT = Path(__file__).resolve().parents[1]
if str(_SWARM_ROOT) not in sys.path:
    sys.path.insert(0, str(_SWARM_ROOT))

from swarm_cli import backends


class BackendsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = {
            k: os.environ.get(k)
            for k in (
                "SWARM_CURSOR_CMD",
                "SWARM_AGENT_CMD",
                "SWARM_CLAUDE_CMD",
                "SWARM_CODEX_CMD",
                "SWARM_AGY_CMD",
                "SWARM_MOCK_CMD",
                "SWARM_BACKEND",
            )
        }
        for k in self._saved_env:
            os.environ.pop(k, None)

    def tearDown(self) -> None:
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_cursor_command_env_precedence_and_takeover(self) -> None:
        os.environ["SWARM_AGENT_CMD"] = "/opt/agent"
        self.assertEqual(backends.resolve_binary("cursor"), "/opt/agent")
        os.environ["SWARM_CURSOR_CMD"] = "/opt/cursor-agent"
        self.assertEqual(backends.resolve_binary("cursor"), "/opt/cursor-agent")

        cmd = backends.build_turn_command(
            "cursor",
            worktree="/tmp/wt",
            swarm_dir="/repo/.git/swarm/r1",
            prompt="hello world",
            chat_id="chat-123",
            model="sonnet-4",
        )
        self.assertEqual(
            cmd.argv,
            [
                "/opt/cursor-agent",
                "-p",
                "--force",
                "--trust",
                "--approve-mcps",
                "--workspace",
                "/tmp/wt",
                "--add-dir",
                "/repo/.git/swarm/r1",
                "--output-format",
                "json",
                "--resume",
                "chat-123",
                "--model",
                "sonnet-4",
                "--",
                "hello world",
            ],
        )
        self.assertIsNone(cmd.stdin_text)
        self.assertEqual(
            backends.takeover_command("cursor", "/tmp/my wt", "chat-123"),
            "/opt/cursor-agent --workspace '/tmp/my wt' --resume chat-123",
        )

    def test_cursor_create_chat_allocation_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "fake-cursor"
            fake.write_text("#!/bin/sh\necho chat-from-create\n", encoding="utf-8")
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            os.environ["SWARM_CURSOR_CMD"] = str(fake)
            self.assertEqual(backends.allocate_chat_id("cursor", tmp), "chat-from-create")

            fake.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            self.assertEqual(backends.allocate_chat_id("cursor", tmp), "")
            self.assertEqual(
                backends.extract_session_id("cursor", '{"session_id": "sess-fallback"}'),
                "sess-fallback",
            )

    def test_claude_session_id_vs_resume_and_takeover(self) -> None:
        os.environ["SWARM_CLAUDE_CMD"] = "claude"
        cid = backends.allocate_chat_id("claude", "/tmp/wt")
        self.assertEqual(len(cid), 36)  # UUID

        turn1 = backends.build_turn_command(
            "claude",
            worktree="/tmp/wt",
            swarm_dir="/repo/.git/swarm/r1",
            prompt="turn one",
            chat_id=cid,
            model="opus",
            session_started=False,
        )
        self.assertEqual(
            turn1.argv,
            [
                "claude",
                "-p",
                "--dangerously-skip-permissions",
                "--output-format",
                "json",
                "--add-dir",
                "/repo/.git/swarm/r1",
                "--session-id",
                cid,
                "--model",
                "opus",
                "--",
                "turn one",
            ],
        )
        self.assertEqual(turn1.cwd, "/tmp/wt")
        self.assertIsNone(turn1.stdin_text)

        turn2 = backends.build_turn_command(
            "claude",
            worktree="/tmp/wt",
            swarm_dir="/repo/.git/swarm/r1",
            prompt="turn two",
            chat_id=cid,
            session_started=True,
        )
        self.assertIn("--resume", turn2.argv)
        self.assertNotIn("--session-id", turn2.argv)
        self.assertEqual(
            backends.takeover_command("claude", "/tmp/wt", cid),
            f"cd /tmp/wt && claude --resume {cid}",
        )

    def test_codex_turn1_resume_stdin_jsonl_and_takeover(self) -> None:
        os.environ["SWARM_CODEX_CMD"] = "codex"
        turn1 = backends.build_turn_command(
            "codex",
            worktree="/tmp/wt",
            swarm_dir="/repo/.git/swarm/r1",
            prompt="do task",
            chat_id="",
            model="gpt-5",
        )
        self.assertEqual(
            turn1.argv,
            [
                "codex",
                "exec",
                "--dangerously-bypass-approvals-and-sandbox",
                "--trust",
                "--skip-git-repo-check",
                "-C",
                "/tmp/wt",
                "--add-dir",
                "/repo/.git/swarm/r1",
                "--json",
                "-m",
                "gpt-5",
                "-",
            ],
        )
        self.assertEqual(turn1.stdin_text, "do task")

        jsonl = '{"type":"thread.started","thread_id":"th-999"}\n{"type":"done"}\n'
        tid = backends.extract_session_id("codex", jsonl)
        self.assertEqual(tid, "th-999")

        turn2 = backends.build_turn_command(
            "codex",
            worktree="/tmp/wt",
            swarm_dir="/repo/.git/swarm/r1",
            prompt="follow up",
            chat_id=tid or "",
            model="gpt-5",
            session_started=True,
        )
        self.assertEqual(
            turn2.argv,
            [
                "codex",
                "exec",
                "resume",
                "--dangerously-bypass-approvals-and-sandbox",
                "--trust",
                "--skip-git-repo-check",
                "--json",
                "-m",
                "gpt-5",
                "th-999",
                "-",
            ],
        )
        self.assertEqual(turn2.cwd, "/tmp/wt")
        self.assertEqual(turn2.stdin_text, "follow up")
        self.assertEqual(
            backends.takeover_command("codex", "/tmp/wt", "th-999"),
            "cd /tmp/wt && codex resume th-999",
        )

    def test_agy_command_conversation_id_and_takeover(self) -> None:
        os.environ["SWARM_AGY_CMD"] = "agy"
        turn1 = backends.build_turn_command(
            "agy",
            worktree="/tmp/wt",
            swarm_dir="/repo/.git/swarm/r1",
            prompt="go",
            model="gemini-3",
        )
        self.assertEqual(
            turn1.argv,
            [
                "agy",
                "--dangerously-skip-permissions",
                "--output-format",
                "json",
                "--add-dir",
                "/repo/.git/swarm/r1",
                "--model",
                "gemini-3",
                "-p=go",
            ],
        )
        self.assertIsNone(turn1.stdin_text)
        cid = backends.extract_session_id("agy", '{"conversation_id":"conv-42"}')
        self.assertEqual(cid, "conv-42")

        turn2 = backends.build_turn_command(
            "agy",
            worktree="/tmp/wt",
            swarm_dir="/repo/.git/swarm/r1",
            prompt="--- New Board Messages ---\n#2 [w1]: next",
            chat_id=cid or "",
        )
        self.assertEqual(
            turn2.argv,
            [
                "agy",
                "--dangerously-skip-permissions",
                "--output-format",
                "json",
                "--add-dir",
                "/repo/.git/swarm/r1",
                "--resume",
                "conv-42",
                "-p=--- New Board Messages ---\n#2 [w1]: next",
            ],
        )
        self.assertEqual(
            backends.takeover_command("agy", "/tmp/wt", "conv-42"),
            "cd /tmp/wt && agy --resume conv-42",
        )


if __name__ == "__main__":
    unittest.main()
