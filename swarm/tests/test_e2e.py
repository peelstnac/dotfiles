"""End-to-end tests for 3-tier, 2-tier, crash/cursor, coalescing, max-turns, stall, and stop."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

_SWARM_ROOT = Path(__file__).resolve().parents[1]
_SWARM_BIN = _SWARM_ROOT / "bin" / "swarm"
if str(_SWARM_ROOT) not in sys.path:
    sys.path.insert(0, str(_SWARM_ROOT))

from swarm_cli import board


def _run_cmd(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    stdin_text: str | None = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(cwd),
        env=env,
        input=stdin_text,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        text=True,
        capture_output=True,
        check=True,
    ).stdout


def _parse_kv(output: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in output.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip()
    return out


class EndToEndSwarmTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="swarm-e2e-")
        self.base = Path(self.tmp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.wt_dir = self.base / "worktrees"

        _git(self.repo, "init")
        _git(self.repo, "config", "user.name", "Test")
        _git(self.repo, "config", "user.email", "test@local")
        (self.repo / "base.txt").write_text("v1\n", encoding="utf-8")
        _git(self.repo, "add", "base.txt")
        _git(self.repo, "commit", "-m", "init")

    def tearDown(self) -> None:
        # Ensure any leftover test runners are cleaned up.
        swarm_state = self.repo / ".git" / "swarm"
        if swarm_state.is_dir():
            for child in swarm_state.iterdir():
                if (child / "meta.json").is_file():
                    _run_cmd([str(_SWARM_BIN), "stop", child.name], cwd=self.repo, env=self._env())
        self.tmp.cleanup()

    def _env(self, mock_script: Path | None = None) -> dict[str, str]:
        env = os.environ.copy()
        for var in ("SWARM_DIR", "SWARM_AGENT", "SWARM_RUN_ID", "SWARM_WORKTREE", "SWARM_BRANCH"):
            env.pop(var, None)
        env["SWARM_WORKTREE_DIR"] = str(self.wt_dir)
        if mock_script is not None:
            env["SWARM_MOCK_CMD"] = str(mock_script)
        else:
            env.pop("SWARM_MOCK_CMD", None)
        return env

    def _write_mock(self, name: str, code: str) -> Path:
        path = self.base / f"{name}.py"
        path.write_text(code, encoding="utf-8")
        return path

    def test_3tier_full_flow_with_dirty_snapshot_and_context_firewall(self) -> None:
        # Make repo dirty + add untracked file before swarm start.
        (self.repo / "base.txt").write_text("v1-dirty\n", encoding="utf-8")
        (self.repo / "untracked.txt").write_text("wip\n", encoding="utf-8")
        status_before = _git(self.repo, "status", "--porcelain")

        mock = self._write_mock(
            "mock_3tier",
            """
import json, os, subprocess, sys
from pathlib import Path

prompt = sys.stdin.read()
agent = os.environ["SWARM_AGENT"]
sdir = Path(os.environ["SWARM_DIR"])
wt = Path(os.environ["SWARM_WORKTREE"])
run_id = os.environ["SWARM_RUN_ID"]
branch = os.environ["SWARM_BRANCH"]
chat_id = sys.argv[sys.argv.index("--chat-id") + 1]

state_file = sdir / f".mock-{agent}-turns"
turn = int(state_file.read_text()) + 1 if state_file.exists() else 1
state_file.write_text(str(turn))

if agent == "orchestrator":
    if turn == 1:
        assert (wt / "base.txt").read_text() == "v1-dirty\\n"
        assert (wt / "untracked.txt").read_text() == "wip\\n"
        assert branch == f"swarm/{run_id}"
        subprocess.run(["swarm", "add", "w1", "--write", "--backend", "mock", "build feature"], check=True)
        subprocess.run(["swarm", "add", "verifier", "--backend", "mock", "wait for w1 and verify"], check=True)
    else:
        assert "VERIFIED_OK" in prompt
        subprocess.run(["git", "merge", "--no-edit", f"{branch}-w1"], cwd=str(wt), check=True)
        (sdir / "report.md").write_text(
            f"# Final Report\\n\\nMerged {branch}-w1 onto {branch}.\\nVerified: VERIFIED_OK\\n",
            encoding="utf-8",
        )
elif agent == "w1":
    assert branch == f"swarm/{run_id}-w1"
    (wt / "feature.txt").write_text("feature-done\\n", encoding="utf-8")
    subprocess.run(["git", "add", "feature.txt"], cwd=str(wt), check=True)
    subprocess.run(["git", "commit", "-m", "add feature"], cwd=str(wt), check=True)
    subprocess.run(["swarm", "post", "@verifier [done] feature committed"], check=True)
elif agent == "verifier":
    assert branch == f"swarm/{run_id}"
    if "feature committed" in prompt:
        subprocess.run(["swarm", "post", "@orchestrator [done] VERIFIED_OK"], check=True)

print(json.dumps({"session_id": chat_id, "agent": agent, "turn": turn}))
""",
        )

        env = self._env(mock)
        proc = _run_cmd(
            [str(_SWARM_BIN), "start", "--brief", "-", "--backend", "mock", "--wait"],
            cwd=self.repo,
            env=env,
            stdin_text="Implement feature.txt and verify it.",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        # Context firewall: stdout contains ONLY report.md.
        self.assertIn("# Final Report", proc.stdout)
        self.assertIn("VERIFIED_OK", proc.stdout)
        self.assertNotIn("feature committed", proc.stdout)

        # User working tree untouched.
        self.assertEqual(_git(self.repo, "status", "--porcelain"), status_before)

        # Inspect run state, verify worktrees pruned and branch preserved with merged feature.txt.
        runs = list((self.repo / ".git" / "swarm").iterdir())
        self.assertEqual(len(runs), 1)
        run_id = runs[0].name
        meta = board.load_meta(runs[0])
        self.assertEqual(meta["status"], "done")
        self.assertTrue(meta["snapshotted"])
        self.assertFalse((self.wt_dir / run_id).exists())
        tree_files = _git(self.repo, "ls-tree", "-r", "--name-only", f"swarm/{run_id}").splitlines()
        self.assertIn("feature.txt", tree_files)
        self.assertIn("untracked.txt", tree_files)

        # `swarm result`, `swarm status`, `swarm watch --no-follow`, `swarm clean`.
        res = _run_cmd([str(_SWARM_BIN), "result", run_id], cwd=self.repo, env=env)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout, proc.stdout)

        st = _run_cmd([str(_SWARM_BIN), "status", run_id], cwd=self.repo, env=env)
        self.assertEqual(st.returncode, 0)
        self.assertIn("status:  done", st.stdout)

        wtch = _run_cmd([str(_SWARM_BIN), "watch", run_id, "--no-follow"], cwd=self.repo, env=env)
        self.assertEqual(wtch.returncode, 0)
        self.assertIn("VERIFIED_OK", wtch.stdout)

        cln = _run_cmd([str(_SWARM_BIN), "clean", run_id], cwd=self.repo, env=env)
        self.assertEqual(cln.returncode, 0)
        self.assertFalse(runs[0].exists())
        # Branch still exists after clean!
        self.assertTrue(_git(self.repo, "rev-parse", f"swarm/{run_id}").strip())

    def test_2tier_init_add_post_read_wait_finish(self) -> None:
        mock = self._write_mock(
            "mock_2tier",
            """
import json, os, subprocess, sys

prompt = sys.stdin.read()
agent = os.environ["SWARM_AGENT"]
chat_id = sys.argv[sys.argv.index("--chat-id") + 1]
model = sys.argv[sys.argv.index("--model") + 1]

if "follow-up" in prompt:
    subprocess.run(["swarm", "post", f"@coordinator got follow-up model={model}"], check=True)
else:
    subprocess.run(["swarm", "post", "unmentioned noise"], check=True)
    subprocess.run(["swarm", "post", f"@coordinator [done] initial model={model}"], check=True)

print(json.dumps({"session_id": chat_id}))
""",
        )
        env = self._env(mock)
        init_proc = _run_cmd(
            [str(_SWARM_BIN), "init", "--backend", "mock", "--model", "default-m"],
            cwd=self.repo,
            env=env,
        )
        self.assertEqual(init_proc.returncode, 0, msg=init_proc.stderr)
        info = _parse_kv(init_proc.stdout)
        run_id = info["id"]
        run_dir = Path(info["dir"])
        meta = board.load_meta(run_dir)
        self.assertEqual(meta["mode"], "2-tier")
        self.assertTrue(meta["agents"]["coordinator"]["external"])

        add_proc = _run_cmd([str(_SWARM_BIN), "add", "w1", "--write", "do part 1"], cwd=self.repo, env=env)
        self.assertEqual(add_proc.returncode, 0, msg=add_proc.stderr)

        wait_proc = _run_cmd(
            [str(_SWARM_BIN), "wait", "--as", "coordinator", "--timeout", "10"],
            cwd=self.repo,
            env=env,
        )
        self.assertEqual(wait_proc.returncode, 0, msg=wait_proc.stderr)
        self.assertIn("initial model=default-m", wait_proc.stdout)
        self.assertIn("1 unmentioned post", wait_proc.stdout)

        # Test positional run ID on `swarm post`.
        post_proc = _run_cmd([str(_SWARM_BIN), "post", run_id, "@w1 follow-up please"], cwd=self.repo, env=env)
        self.assertEqual(post_proc.returncode, 0, msg=post_proc.stderr)

        wait2 = _run_cmd([str(_SWARM_BIN), "wait", "--timeout", "10"], cwd=self.repo, env=env)
        self.assertEqual(wait2.returncode, 0, msg=wait2.stderr)
        self.assertIn("got follow-up model=default-m", wait2.stdout)

        # --seqs fetches exact post without regressing cursor.
        cur_before = board.get_cursor(run_dir, "coordinator")
        seq_proc = _run_cmd([str(_SWARM_BIN), "read", "--seqs", "1"], cwd=self.repo, env=env)
        self.assertEqual(seq_proc.returncode, 0)
        self.assertIn("#1 [coordinator]", seq_proc.stdout)
        self.assertEqual(board.get_cursor(run_dir, "coordinator"), cur_before)

        fin_proc = _run_cmd([str(_SWARM_BIN), "finish", run_id], cwd=self.repo, env=env)
        self.assertEqual(fin_proc.returncode, 0, msg=fin_proc.stderr)
        self.assertEqual(board.load_meta(run_dir)["status"], "done")
        self.assertFalse((self.wt_dir / run_id).exists())
        self.assertTrue(_git(self.repo, "rev-parse", f"swarm/{run_id}").strip())

    def test_worker_crash_preserves_cursor_and_notifies_orchestrator_once(self) -> None:
        mock = self._write_mock(
            "mock_crash",
            """
import json, os, subprocess, sys
from pathlib import Path

prompt = sys.stdin.read()
agent = os.environ["SWARM_AGENT"]
sdir = Path(os.environ["SWARM_DIR"])
chat_id = sys.argv[sys.argv.index("--chat-id") + 1]

if agent == "orchestrator":
    if "exited with code 7" in prompt:
        (sdir / "report.md").write_text("Handled flaky crash cleanly.\\n", encoding="utf-8")
    else:
        subprocess.run(["swarm", "add", "flaky", "--backend", "mock", "crash now"], check=True)
    print(json.dumps({"session_id": chat_id}))
elif agent == "flaky":
    # Even if a managed worker calls `swarm read` mid-turn and then crashes, cursor must NOT advance.
    subprocess.run(["swarm", "read"], check=True)
    sys.stderr.write("boom fatal error\\n")
    sys.exit(7)
""",
        )
        env = self._env(mock)
        proc = _run_cmd(
            [str(_SWARM_BIN), "start", "--brief", "-", "--backend", "mock", "--wait"],
            cwd=self.repo,
            env=env,
            stdin_text="Test crash handling.",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        self.assertIn("Handled flaky crash cleanly.", proc.stdout)

        run_dir = next((self.repo / ".git" / "swarm").iterdir())
        meta = board.load_meta(run_dir)
        # Flaky ran exactly once (no crash loop) and its cursor stayed at seq-1 (not advanced!).
        self.assertEqual(meta["agents"]["flaky"]["turns"], 1)
        self.assertEqual(meta["agents"]["flaky"]["last_exit"], 7)
        posts = board.read_posts(run_dir)
        flaky_assign = next(p["seq"] for p in posts if "flaky" in p["mentions"])
        self.assertLess(board.get_cursor(run_dir, "flaky"), flaky_assign)

    def test_serialization_and_coalescing(self) -> None:
        mock = self._write_mock(
            "mock_coalesce",
            """
import json, os, subprocess, sys, time
from pathlib import Path

prompt = sys.stdin.read()
agent = os.environ["SWARM_AGENT"]
sdir = Path(os.environ["SWARM_DIR"])
chat_id = sys.argv[sys.argv.index("--chat-id") + 1]

lock = sdir / f".active-{agent}"
if lock.exists():
    sys.stderr.write("CONCURRENT OVERLAP DETECTED\\n")
    sys.exit(9)
lock.write_text("busy")
try:
    turn_f = sdir / f".turns-{agent}"
    turn = int(turn_f.read_text()) + 1 if turn_f.exists() else 1
    turn_f.write_text(str(turn))
    if turn == 1:
        time.sleep(0.5)
        subprocess.run(["swarm", "post", "@coordinator turn1-done"], check=True)
    else:
        has_both = ("msg-A" in prompt) and ("msg-B" in prompt)
        subprocess.run(["swarm", "post", f"@coordinator turn2 coalesced={has_both}"], check=True)
finally:
    lock.unlink(missing_ok=True)
print(json.dumps({"session_id": chat_id}))
""",
        )
        env = self._env(mock)
        init_out = _parse_kv(_run_cmd([str(_SWARM_BIN), "init", "--backend", "mock"], cwd=self.repo, env=env).stdout)
        run_id = init_out["id"]
        _run_cmd([str(_SWARM_BIN), "add", "slow", "start slow turn"], cwd=self.repo, env=env)
        time.sleep(0.2)  # slow is now mid-turn 1
        _run_cmd([str(_SWARM_BIN), "post", "@slow msg-A"], cwd=self.repo, env=env)
        _run_cmd([str(_SWARM_BIN), "post", "@slow msg-B"], cwd=self.repo, env=env)

        w1 = _run_cmd([str(_SWARM_BIN), "wait", "--timeout", "10"], cwd=self.repo, env=env)
        self.assertEqual(w1.returncode, 0, msg=w1.stderr)
        if "coalesced=True" not in w1.stdout:
            w2 = _run_cmd([str(_SWARM_BIN), "wait", "--timeout", "10"], cwd=self.repo, env=env)
            self.assertEqual(w2.returncode, 0, msg=w2.stderr)
            self.assertIn("coalesced=True", w2.stdout)

        _run_cmd([str(_SWARM_BIN), "finish", run_id], cwd=self.repo, env=env)

    def test_max_turns_fuse_stops_runaway_ping_pong(self) -> None:
        mock = self._write_mock(
            "mock_pingpong",
            """
import json, os, subprocess, sys
from pathlib import Path

prompt = sys.stdin.read()
agent = os.environ["SWARM_AGENT"]
sdir = Path(os.environ["SWARM_DIR"])
chat_id = sys.argv[sys.argv.index("--chat-id") + 1]

if agent == "orchestrator":
    if "max-turns cap" in prompt:
        (sdir / "report.md").write_text("Stopped by max-turns fuse.\\n", encoding="utf-8")
    else:
        subprocess.run(["swarm", "add", "ping", "--backend", "mock", "ping pong forever"], check=True)
        subprocess.run(["swarm", "add", "pong", "--backend", "mock", "reply to ping"], check=True)
elif agent == "ping":
    subprocess.run(["swarm", "post", "@pong ball"], check=True)
elif agent == "pong":
    subprocess.run(["swarm", "post", "@ping ball"], check=True)

print(json.dumps({"session_id": chat_id}))
""",
        )
        env = self._env(mock)
        proc = _run_cmd(
            [str(_SWARM_BIN), "start", "--brief", "-", "--backend", "mock", "--max-turns", "4", "--wait"],
            cwd=self.repo,
            env=env,
            stdin_text="Test max-turns fuse.",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        self.assertIn("Stopped by max-turns fuse.", proc.stdout)
        run_dir = next((self.repo / ".git" / "swarm").iterdir())
        posts = board.read_posts(run_dir)
        cap_notices = [p for p in posts if p["from"] == "system" and "max-turns cap (4)" in p["body"]]
        self.assertEqual(len(cap_notices), 1)

    def test_all_idle_stall_detection_wakes_orchestrator(self) -> None:
        mock = self._write_mock(
            "mock_stall",
            """
import json, os, subprocess, sys
from pathlib import Path

prompt = sys.stdin.read()
agent = os.environ["SWARM_AGENT"]
sdir = Path(os.environ["SWARM_DIR"])
chat_id = sys.argv[sys.argv.index("--chat-id") + 1]

if agent == "orchestrator":
    if "all agents are idle" in prompt:
        (sdir / "report.md").write_text("Recovered from all-idle stall.\\n", encoding="utf-8")
    else:
        subprocess.run(["swarm", "add", "silent", "--backend", "mock", "forget to mention lead"], check=True)
elif agent == "silent":
    subprocess.run(["swarm", "post", "finished silently without mentioning anyone"], check=True)

print(json.dumps({"session_id": chat_id}))
""",
        )
        env = self._env(mock)
        proc = _run_cmd(
            [str(_SWARM_BIN), "start", "--brief", "-", "--backend", "mock", "--wait"],
            cwd=self.repo,
            env=env,
            stdin_text="Test stall notice.",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        self.assertIn("Recovered from all-idle stall.", proc.stdout)

    def test_stop_kills_pgid_prints_takeover_and_result_tail(self) -> None:
        mock = self._write_mock(
            "mock_sleep",
            """
import json, sys, time
chat_id = sys.argv[sys.argv.index("--chat-id") + 1]
sys.stdout.write(json.dumps({"session_id": chat_id}) + "\\n")
sys.stdout.flush()
sys.stderr.write("line-from-stderr\\n")
sys.stderr.flush()
time.sleep(30)
""",
        )
        env = self._env(mock)
        start_proc = _run_cmd(
            [str(_SWARM_BIN), "start", "--brief", "-", "--backend", "mock"],
            cwd=self.repo,
            env=env,
            stdin_text="Long running task.",
        )
        self.assertEqual(start_proc.returncode, 0, msg=start_proc.stderr)
        run_id = _parse_kv(start_proc.stdout)["id"]
        run_dir = self.repo / ".git" / "swarm" / run_id

        # Wait until orchestrator actually starts and gets a PID + chat_id.
        deadline = time.monotonic() + 5.0
        orch_pid = None
        while time.monotonic() < deadline:
            meta = board.load_meta(run_dir)
            orch = meta["agents"]["orchestrator"]
            if orch.get("pid") and orch.get("chat_id"):
                orch_pid = orch["pid"]
                break
            time.sleep(0.05)
        self.assertIsNotNone(orch_pid, "orchestrator did not start in time")

        stop_proc = _run_cmd([str(_SWARM_BIN), "stop", run_id], cwd=self.repo, env=env)
        self.assertEqual(stop_proc.returncode, 0, msg=stop_proc.stderr)
        self.assertIn("resume commands:", stop_proc.stdout)
        self.assertIn("orchestrator:", stop_proc.stdout)
        self.assertIn("--resume mock-", stop_proc.stdout)

        # Verify process is gone and worktree is preserved for takeover.
        meta_after = board.load_meta(run_dir)
        self.assertEqual(meta_after["status"], "stopped")
        with self.assertRaises(ProcessLookupError):
            os.kill(orch_pid, 0)
        self.assertTrue(Path(meta_after["agents"]["orchestrator"]["worktree"]).is_dir())

        # `swarm result` without report.md returns exit 1 + bounded tail.
        res_proc = _run_cmd([str(_SWARM_BIN), "result", run_id], cwd=self.repo, env=env)
        self.assertEqual(res_proc.returncode, 1)
        self.assertIn("status: stopped", res_proc.stdout)
        self.assertIn("line-from-stderr", res_proc.stdout)

        # `swarm clean --all` removes stopped run and its worktrees.
        cln_proc = _run_cmd([str(_SWARM_BIN), "clean", "--all"], cwd=self.repo, env=env)
        self.assertEqual(cln_proc.returncode, 0)
        self.assertFalse(run_dir.exists())
        self.assertFalse((self.wt_dir / run_id).exists())

    def test_2tier_stall_detection_and_no_false_stall_after_normal_reply(self) -> None:
        mock = self._write_mock(
            "mock_2tier_stall",
            """
import json, os, subprocess, sys
agent = os.environ["SWARM_AGENT"]
chat_id = sys.argv[sys.argv.index("--chat-id") + 1]
if agent == "quiet":
    subprocess.run(["swarm", "post", "done without mention"], check=True)
else:
    subprocess.run(["swarm", "post", "@coordinator [done] loud reply"], check=True)
print(json.dumps({"session_id": chat_id}))
""",
        )
        env = self._env(mock)
        init_info = _parse_kv(_run_cmd([str(_SWARM_BIN), "init", "--backend", "mock"], cwd=self.repo, env=env).stdout)
        run_id = init_info["id"]
        run_dir = Path(init_info["dir"])

        # Worker `quiet` forgets @coordinator -> runner posts single [system] @coordinator stall notice.
        _run_cmd([str(_SWARM_BIN), "add", "quiet", "do quietly"], cwd=self.repo, env=env)
        w1 = _run_cmd([str(_SWARM_BIN), "wait", "--timeout", "10"], cwd=self.repo, env=env)
        self.assertEqual(w1.returncode, 0, msg=w1.stderr)
        self.assertIn("all workers are idle", w1.stdout)

        # Worker `loud` properly mentions @coordinator -> NO false stall after coordinator reads it.
        _run_cmd([str(_SWARM_BIN), "add", "loud", "do loudly"], cwd=self.repo, env=env)
        w2 = _run_cmd([str(_SWARM_BIN), "wait", "--timeout", "10"], cwd=self.repo, env=env)
        self.assertEqual(w2.returncode, 0, msg=w2.stderr)
        self.assertIn("loud reply", w2.stdout)

        time.sleep(0.45)
        stalls = [p for p in board.read_posts(run_dir) if p["from"] == "system" and "all workers are idle" in p["body"]]
        self.assertEqual(len(stalls), 1)
        _run_cmd([str(_SWARM_BIN), "finish", run_id], cwd=self.repo, env=env)

    def test_post_stdin_unread_footer_and_read_filters(self) -> None:
        mock = self._write_mock(
            "mock_noop",
            'import json, sys; print(json.dumps({"session_id": sys.argv[sys.argv.index("--chat-id")+1]}))\n',
        )
        env = self._env(mock)
        init_info = _parse_kv(_run_cmd([str(_SWARM_BIN), "init", "--backend", "mock"], cwd=self.repo, env=env).stdout)
        run_id = init_info["id"]

        # Add worker using `--brief -` from stdin.
        add_p = _run_cmd(
            [str(_SWARM_BIN), "add", "helper", "--brief", "-"],
            cwd=self.repo,
            env=env,
            stdin_text="Brief from stdin.",
        )
        self.assertEqual(add_p.returncode, 0, msg=add_p.stderr)

        # Post via piped stdin with `-`, and via piped stdin with no text args.
        p1 = _run_cmd([str(_SWARM_BIN), "post", "--as", "helper", "-"], cwd=self.repo, env=env, stdin_text="plain chatter")
        self.assertEqual(p1.returncode, 0, msg=p1.stderr)
        p2 = _run_cmd(
            [str(_SWARM_BIN), "post", "--as", "helper"],
            cwd=self.repo,
            env=env,
            stdin_text="@coordinator ping from stdin",
        )
        self.assertEqual(p2.returncode, 0, msg=p2.stderr)

        # Coordinator posts without reading first -> receives unread @mentions footer.
        p3 = _run_cmd([str(_SWARM_BIN), "post", "another note"], cwd=self.repo, env=env)
        self.assertEqual(p3.returncode, 0, msg=p3.stderr)
        self.assertIn("unread @mentions:", p3.stdout)

        # `swarm read --mentions` returns mention + skipped hint and advances cursor.
        r1 = _run_cmd([str(_SWARM_BIN), "read", "--mentions"], cwd=self.repo, env=env)
        self.assertEqual(r1.returncode, 0, msg=r1.stderr)
        self.assertIn("ping from stdin", r1.stdout)
        self.assertIn("unmentioned post", r1.stdout)

        # `swarm read --since 0` reads full history.
        r2 = _run_cmd([str(_SWARM_BIN), "read", "--since", "0"], cwd=self.repo, env=env)
        self.assertEqual(r2.returncode, 0, msg=r2.stderr)
        self.assertIn("Brief from stdin.", r2.stdout)
        self.assertIn("plain chatter", r2.stdout)

        _run_cmd([str(_SWARM_BIN), "finish", run_id], cwd=self.repo, env=env)

    def test_worker_helper_spawn_preludes_and_kill_lifecycle(self) -> None:
        mock = self._write_mock(
            "mock_helpers_and_kill",
            """
import json, os, subprocess, sys, time
from pathlib import Path

prompt = sys.stdin.read()
agent = os.environ["SWARM_AGENT"]
sdir = Path(os.environ["SWARM_DIR"])
wt = Path(os.environ["SWARM_WORKTREE"])
run_id = os.environ["SWARM_RUN_ID"]
branch = os.environ["SWARM_BRANCH"]
chat_id = sys.argv[sys.argv.index("--chat-id") + 1]

tf = sdir / f".turns-{agent}"
turn = int(tf.read_text()) + 1 if tf.exists() else 1
tf.write_text(str(turn))

if agent == "orchestrator":
    if turn == 1:
        # Verify native_swarm principles in turn-1 orchestrator prelude.
        assert "Do not do technical work inline" in prompt
        assert "wakeup doorbell, never a CC" in prompt
        assert "[done]" in prompt
        assert "swarm kill <name>" in prompt
        subprocess.run(["swarm", "add", "builder", "--write", "--backend", "mock", "build via helper"], check=True)
        subprocess.run(["swarm", "add", "runaway", "--write", "--backend", "mock", "sleep forever"], check=True)
        subprocess.run(["swarm", "add", "ro-reader", "--backend", "mock", "read only"], check=True)
    else:
        # Turn 2+ must NOT repeat the turn-1 prelude (KV-cache friendly delta only).
        assert "Do not do technical work inline" not in prompt
        assert "HELPER_INTEGRATED" in prompt
        # Kill runaway (--write) AND ro-reader (read-only); shared orchestrator worktree must survive!
        subprocess.run(["swarm", "kill", "runaway"], check=True)
        subprocess.run(["swarm", "kill", "ro-reader"], check=True)
        assert wt.is_dir()
        subprocess.run(["swarm", "post", "@runaway @all should not wake killed worker"], check=True)
        subprocess.run(["git", "merge", "--no-edit", f"{branch}-builder"], cwd=str(wt), check=True)
        (sdir / "report.md").write_text("Helpers integrated and runaway killed.\\n", encoding="utf-8")
elif agent == "builder":
    if turn == 1:
        assert "report to: `@orchestrator`" in prompt
        assert "wakeup doorbell, never a CC" in prompt
        (wt / "from_builder.txt").write_text("builder-base\\n", encoding="utf-8")
        subprocess.run(["git", "add", "from_builder.txt"], cwd=str(wt), check=True)
        subprocess.run(["git", "commit", "-m", "builder base"], cwd=str(wt), check=True)
        # Worker spawns its own --write helper branched from builder's branch.
        subprocess.run(["swarm", "add", "sub", "--write", "--backend", "mock", "add sub file"], check=True)
    else:
        assert "SUB_READY" in prompt
        # Worker cannot kill peer it did not add (`runaway`).
        bad_kill = subprocess.run(["swarm", "kill", "runaway"], capture_output=True, text=True)
        assert bad_kill.returncode == 2
        # Worker CAN merge and kill its own helper (`sub`).
        subprocess.run(["git", "merge", "--no-edit", f"swarm/{run_id}-sub"], cwd=str(wt), check=True)
        subprocess.run(["swarm", "kill", "sub"], check=True)
        subprocess.run(["swarm", "post", "@orchestrator [done] HELPER_INTEGRATED"], check=True)
elif agent == "sub":
    assert "report to: `@builder`" in prompt
    assert (wt / "from_builder.txt").read_text() == "builder-base\\n"
    (wt / "from_sub.txt").write_text("sub-done\\n", encoding="utf-8")
    subprocess.run(["git", "add", "from_sub.txt"], cwd=str(wt), check=True)
    subprocess.run(["git", "commit", "-m", "sub commit"], cwd=str(wt), check=True)
    subprocess.run(["swarm", "post", "@builder [done] SUB_READY"], check=True)
elif agent == "runaway":
    time.sleep(30)

print(json.dumps({"session_id": chat_id}))
""",
        )
        env = self._env(mock)
        proc = _run_cmd(
            [str(_SWARM_BIN), "start", "--brief", "-", "--backend", "mock", "--wait"],
            cwd=self.repo,
            env=env,
            stdin_text="Verify helpers, preludes, and kill.",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        self.assertIn("Helpers integrated and runaway killed.", proc.stdout)

        run_dir = next((self.repo / ".git" / "swarm").iterdir())
        run_id = run_dir.name
        meta = board.load_meta(run_dir)
        self.assertEqual(meta["agents"]["sub"]["added_by"], "builder")
        self.assertEqual(meta["agents"]["sub"]["state"], "killed")
        self.assertEqual(meta["agents"]["runaway"]["state"], "killed")
        self.assertEqual(meta["agents"]["runaway"]["turns"], 1)

        # Killing `runaway` must NOT have posted a false worker-crash system notice.
        crash_posts = [
            p for p in board.read_posts(run_dir)
            if p["from"] == "system" and "runaway" in p["body"] and "exited with code" in p["body"]
        ]
        self.assertEqual(crash_posts, [])

        # Both builder's and sub's files landed onto swarm/<id>.
        tree_files = _git(self.repo, "ls-tree", "-r", "--name-only", f"swarm/{run_id}").splitlines()
        self.assertIn("from_builder.txt", tree_files)
        self.assertIn("from_sub.txt", tree_files)

        # Lead agent cannot be killed, and `swarm add` on finished run is rejected.
        lead_kill = _run_cmd([str(_SWARM_BIN), "kill", "orchestrator", "--run", run_id], cwd=self.repo, env=env)
        self.assertEqual(lead_kill.returncode, 2)
        inactive_add = _run_cmd([str(_SWARM_BIN), "add", "late", "--run", run_id, "too late"], cwd=self.repo, env=env)
        self.assertEqual(inactive_add.returncode, 2)


if __name__ == "__main__":
    unittest.main()
