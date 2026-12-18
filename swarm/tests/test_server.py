"""Unit and integration tests for `swarm ui` HTTP server (`swarm_cli.server`)."""

from __future__ import annotations

from contextlib import redirect_stdout
import http.client
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

_SWARM_ROOT = Path(__file__).resolve().parents[1]
if str(_SWARM_ROOT) not in sys.path:
    sys.path.insert(0, str(_SWARM_ROOT))

from swarm_cli import board, cli
from swarm_cli.server import create_server, serve_ui


def _make_run(
    state_root: Path,
    run_id: str,
    *,
    mode: str = "3-tier",
    status: str = "running",
    runner_pid: int | None = None,
    created_at: str = "2026-12-17T10:00:00Z",
    agents: dict | None = None,
    brief_md: str = "",
    report_md: str = "",
) -> Path:
    run_dir = state_root / run_id
    for sub in ("cursors", "artifacts", "logs"):
        (run_dir / sub).mkdir(parents=True, exist_ok=True)
    meta = {
        "id": run_id,
        "mode": mode,
        "status": status,
        "created_at": created_at,
        "updated_at": created_at,
        "repo_root": "/tmp/demo-repo",
        "branch": f"swarm/{run_id}",
        "base_sha": "abc1234",
        "snapshotted": mode == "3-tier",
        "default_backend": "cursor",
        "default_model": "gemini-4-neon-xhigh",
        "worker_backend": "cursor",
        "worker_model": "gpt-6.3-astra-xhigh",
        "max_turns": 50,
        "total_turns": 3,
        "runner_pid": runner_pid,
        "runner_pgid": runner_pid,
        "agents": agents or {},
    }
    board.atomic_write_json(run_dir / "meta.json", meta)
    if brief_md:
        (run_dir / "brief.md").write_text(brief_md, encoding="utf-8")
    if report_md:
        (run_dir / "report.md").write_text(report_md, encoding="utf-8")
    return run_dir


class SwarmServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="swarm-test-server-")
        self.state_root = Path(self._tmp.name) / "state"
        self.state_root.mkdir(parents=True, exist_ok=True)

        # Active 3-tier run (use current process PID as alive runner & worker PID)
        self.active_id = "20261217-120000-a1b2"
        self.active_dir = _make_run(
            self.state_root,
            self.active_id,
            mode="3-tier",
            status="running",
            runner_pid=os.getpid(),
            created_at="2026-12-17T12:00:00Z",
            brief_md="# Task Brief\n\nBuild the live board UI with `stdlib` only.\n",
            agents={
                "orchestrator": {
                    "name": "orchestrator",
                    "role": "orchestrator",
                    "external": False,
                    "backend": "claude",
                    "model": "sonnet",
                    "write": True,
                    "worktree": "/tmp/wt/orch",
                    "branch": f"swarm/{self.active_id}",
                    "chat_id": "chat-orch",
                    "session_started": True,
                    "state": "idle",
                    "turns": 1,
                    "last_exit": 0,
                    "last_error": "",
                    "pid": None,
                },
                "parser": {
                    "name": "parser",
                    "role": "worker",
                    "added_by": "orchestrator",
                    "external": False,
                    "backend": "codex",
                    "model": "gpt-5.2",
                    "write": True,
                    "worktree": "/tmp/wt/parser",
                    "branch": f"swarm/{self.active_id}-parser",
                    "chat_id": "chat-parser",
                    "session_started": True,
                    "state": "running",
                    "turns": 2,
                    "last_exit": 0,
                    "last_error": "",
                    "pid": os.getpid(),
                },
                "verifier": {
                    "name": "verifier",
                    "role": "worker",
                    "added_by": "orchestrator",
                    "external": False,
                    "backend": "agy",
                    "model": "",
                    "write": False,
                    "worktree": "/tmp/wt/orch",
                    "branch": f"swarm/{self.active_id}",
                    "chat_id": "",
                    "session_started": False,
                    "state": "killed",
                    "turns": 0,
                    "last_exit": None,
                    "last_error": "",
                    "pid": None,
                },
            },
        )
        board.post_message(self.active_dir, "user", "@orchestrator Start work on the parser.")
        board.post_message(self.active_dir, "orchestrator", "@parser Own parser.py and see #1.")
        board.post_message(self.active_dir, "parser", "@orchestrator [done] Landed parser fix citing #2.")
        board.post_message(self.active_dir, "system", "[system] @orchestrator all agents idle.")
        board.set_cursor(self.active_dir, "orchestrator", 3)
        board.set_cursor(self.active_dir, "parser", 2)

        # Logs (including a 10-line log and a symlink escape)
        (self.active_dir / "logs" / "parser.log").write_text(
            "\n".join(f"line-{i}" for i in range(1, 11)) + "\n",
            encoding="utf-8",
        )
        (self.active_dir / "logs" / "runner.log").write_text("runner started\n", encoding="utf-8")
        (self.active_dir / "logs" / ".parser.turn-2.out").write_text("temp output\n", encoding="utf-8")
        (self.active_dir / "logs" / "escape.log").symlink_to(self.active_dir / "meta.json")

        # Artifacts (nested + binary + SVG + symlink escape)
        art_dir = self.active_dir / "artifacts"
        (art_dir / "sub").mkdir(parents=True, exist_ok=True)
        (art_dir / "plot.svg").write_text('<svg width="10" height="10"></svg>', encoding="utf-8")
        (art_dir / "sub" / "metrics.json").write_text(json.dumps({"pass": 12, "fail": 0}), encoding="utf-8")
        (art_dir / "sub" / "img.png").write_bytes(b"\x89PNG\r\n\x1a\nfake-png-payload")
        (art_dir / "escape.json").symlink_to(self.active_dir / "meta.json")

        # Finished 2-tier run with report.md
        self.done_id = "20261217-110000-c3d4"
        self.done_dir = _make_run(
            self.state_root,
            self.done_id,
            mode="2-tier",
            status="done",
            runner_pid=None,
            created_at="2026-12-17T11:00:00Z",
            report_md="# Final Report\n\nAll tests passed.\n",
            agents={
                "coordinator": {
                    "name": "coordinator",
                    "role": "coordinator",
                    "external": True,
                    "backend": "cursor",
                    "model": "",
                    "write": True,
                    "worktree": "/tmp/wt/coord",
                    "branch": f"swarm/{self.done_id}",
                    "state": "external",
                    "turns": 0,
                    "pid": None,
                },
                "worker-a": {
                    "name": "worker-a",
                    "role": "worker",
                    "external": False,
                    "backend": "cursor",
                    "model": "sonnet-4",
                    "write": True,
                    "worktree": "/tmp/wt/worker-a",
                    "branch": f"swarm/{self.done_id}-worker-a",
                    "state": "done",
                    "turns": 2,
                    "pid": None,
                },
            },
        )
        board.post_message(self.done_dir, "coordinator", "@worker-a Run checks.")

        # Start read-only server (default allow_steer=False)
        self.server = create_server(self.state_root, host="127.0.0.1", port=0)
        self.host, self.port = self.server.server_address[:2]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def _request(
        self,
        method: str,
        path: str,
        *,
        host: str | None = None,
        port: int | None = None,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection(host or self.host, port or self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()

    def _get_json(self, path: str, *, port: int | None = None) -> tuple[int, dict]:
        status, headers, body = self._request("GET", path, port=port)
        self.assertIn("application/json", headers.get("content-type", ""))
        return status, json.loads(body.decode("utf-8"))

    def test_index_html_offline_csp_and_head(self) -> None:
        status, headers, body = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-type"), "text/html; charset=utf-8")
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        csp = headers.get("content-security-policy", "")
        self.assertIn("default-src 'self' 'unsafe-inline' data: blob:", csp)

        html = body.decode("utf-8")
        # 100% offline: zero external http(s) URLs
        urls = re.findall(r"https?://[^\s\"'<>]+", html)
        self.assertEqual(urls, [], f"Found external URLs in index.html: {urls}")

        # Core UI hooks present (including model visibility hooks)
        for hook in (
            "Live Board",
            "Brief &amp; Report",
            "Worker Logs",
            "Artifacts",
            "Auto-scroll",
            "/api/runs",
            "data-jump-seq",
            "allow_steer",
            "runDefaultsBar",
            "model-combo-pill",
            "post-model-badge",
            "(cli default)",
            "worker_backend",
            "worker_model",
        ):
            self.assertIn(hook, html)

        # HEAD / works cleanly with no body
        h_status, h_headers, h_body = self._request("HEAD", "/")
        self.assertEqual(h_status, 200)
        self.assertEqual(h_body, b"")
        self.assertEqual(int(h_headers.get("content-length", "0")), len(body))

    def test_api_runs_list_and_empty_state(self) -> None:
        status, data = self._get_json("/api/runs")
        self.assertEqual(status, 200)
        self.assertEqual(Path(data["state_root"]).resolve(), self.state_root.resolve())
        self.assertFalse(data["allow_steer"])
        # Active run sorted first and chosen as default initial_run_id
        self.assertEqual(data["initial_run_id"], self.active_id)
        runs = data["runs"]
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[0]["id"], self.active_id)
        self.assertTrue(runs[0]["active"])
        self.assertEqual(runs[0]["mode"], "3-tier")
        self.assertEqual(runs[0]["post_count"], 4)
        self.assertEqual(runs[0]["agent_count"], 3)
        self.assertFalse(runs[0]["report_ready"])
        self.assertTrue(runs[0]["snapshotted"])
        self.assertEqual(runs[0]["default_backend"], "cursor")
        self.assertEqual(runs[0]["default_model"], "gemini-4-neon-xhigh")
        self.assertEqual(runs[0]["worker_backend"], "cursor")
        self.assertEqual(runs[0]["worker_model"], "gpt-6.3-astra-xhigh")

        self.assertEqual(runs[1]["id"], self.done_id)
        self.assertFalse(runs[1]["active"])
        self.assertEqual(runs[1]["mode"], "2-tier")
        self.assertTrue(runs[1]["report_ready"])

        # Explicit initial_run_id is preserved
        srv_init = create_server(self.state_root, initial_run_id=self.done_id, host="127.0.0.1", port=0)
        t_init = threading.Thread(target=srv_init.serve_forever, daemon=True)
        t_init.start()
        try:
            _, port_init = srv_init.server_address[:2]
            st_i, init_data = self._get_json("/api/runs", port=port_init)
            self.assertEqual(st_i, 200)
            self.assertEqual(init_data["initial_run_id"], self.done_id)
        finally:
            srv_init.shutdown()
            srv_init.server_close()
            t_init.join(timeout=5)

        # Empty state_root (0 runs) behaves cleanly
        empty_root = Path(self._tmp.name) / "empty-state"
        srv = create_server(empty_root, host="127.0.0.1", port=0)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            _, port = srv.server_address[:2]
            st, empty_data = self._get_json("/api/runs", port=port)
            self.assertEqual(st, 200)
            self.assertEqual(empty_data["runs"], [])
            self.assertEqual(empty_data["initial_run_id"], "")
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=5)

    def test_api_run_detail_augments_agents_and_filters_escapes(self) -> None:
        status, detail = self._get_json(f"/api/runs/{self.active_id}")
        self.assertEqual(status, 200)
        self.assertEqual(detail["id"], self.active_id)
        self.assertTrue(detail["active"])
        self.assertTrue(detail["runner_alive"])
        self.assertEqual(detail["cursors"]["orchestrator"], 3)
        self.assertEqual(detail["cursors"]["parser"], 2)
        self.assertEqual(detail["cursors"]["verifier"], 0)
        self.assertIn("Build the live board UI", detail["brief_md"])
        self.assertEqual(detail["report_md"], "")
        self.assertFalse(detail["report_ready"])
        self.assertEqual(detail["post_count"], 4)

        # Agent copies include pid_alive and cursor
        agents = detail["meta"]["agents"]
        self.assertTrue(agents["parser"]["pid_alive"])
        self.assertEqual(agents["parser"]["cursor"], 2)
        self.assertFalse(agents["orchestrator"]["pid_alive"])
        self.assertEqual(agents["orchestrator"]["cursor"], 3)

        # Symlink escapes are excluded from artifacts and logs listings
        self.assertEqual(detail["artifacts"], ["plot.svg", "sub/img.png", "sub/metrics.json"])
        self.assertEqual(detail["logs"], ["parser", "runner"])

        # Finished run includes report.md and report_ready=True
        st2, done_detail = self._get_json(f"/api/runs/{self.done_id}")
        self.assertEqual(st2, 200)
        self.assertFalse(done_detail["active"])
        self.assertFalse(done_detail["runner_alive"])
        self.assertTrue(done_detail["report_ready"])
        self.assertIn("All tests passed.", done_detail["report_md"])

    def test_api_board_incremental_since(self) -> None:
        st0, b0 = self._get_json(f"/api/runs/{self.active_id}/board?since=0")
        self.assertEqual(st0, 200)
        self.assertEqual([p["seq"] for p in b0["posts"]], [1, 2, 3, 4])
        self.assertEqual(b0["head"], 4)
        self.assertTrue(b0["active"])
        self.assertEqual(b0["status"], "running")

        st2, b2 = self._get_json(f"/api/runs/{self.active_id}/board?since=2")
        self.assertEqual(st2, 200)
        self.assertEqual([p["seq"] for p in b2["posts"]], [3, 4])
        self.assertEqual(b2["head"], 4)

        st4, b4 = self._get_json(f"/api/runs/{self.active_id}/board?since=4")
        self.assertEqual(st4, 200)
        self.assertEqual(b4["posts"], [])
        self.assertEqual(b4["head"], 4)

        st_bad, err = self._get_json(f"/api/runs/{self.active_id}/board?since=notanint")
        self.assertEqual(st_bad, 400)
        self.assertIn("error", err)

    def test_api_logs_tail_and_escape_protection(self) -> None:
        st, log_data = self._get_json(f"/api/runs/{self.active_id}/logs/parser?tail=4")
        self.assertEqual(st, 200)
        self.assertEqual(log_data["agent"], "parser")
        self.assertEqual(log_data["total_lines"], 10)
        self.assertTrue(log_data["truncated"])
        self.assertEqual(log_data["text"].splitlines(), ["line-7", "line-8", "line-9", "line-10"])

        st_full, full_data = self._get_json(f"/api/runs/{self.active_id}/logs/parser?tail=200")
        self.assertEqual(st_full, 200)
        self.assertFalse(full_data["truncated"])
        self.assertEqual(len(full_data["text"].splitlines()), 10)

        st_404, _ = self._get_json(f"/api/runs/{self.active_id}/logs/nonexistent")
        self.assertEqual(st_404, 404)

        # Traversal and symlink escape attempts MUST return 403
        for bad_path in (
            f"/api/runs/{self.active_id}/logs/../meta.json",
            f"/api/runs/{self.active_id}/logs/%2e%2e",
            f"/api/runs/{self.active_id}/logs/%2e%2e%2fmeta.json",
            f"/api/runs/{self.active_id}/logs/parser.log",
            f"/api/runs/{self.active_id}/logs/escape",
        ):
            bad_st, _, bad_body = self._request("GET", bad_path)
            self.assertEqual(bad_st, 403, f"Expected 403 for {bad_path}, got {bad_st}")
            self.assertNotIn(b"default_backend", bad_body)

    def test_api_artifacts_and_traversal_protection(self) -> None:
        # SVG artifact
        st, hdrs, body = self._request("GET", f"/api/runs/{self.active_id}/artifact/plot.svg")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("content-type"), "image/svg+xml")
        self.assertIn("sandbox", hdrs.get("content-security-policy", ""))
        self.assertIn(b"<svg", body)

        # Nested JSON artifact
        st_j, hdrs_j, body_j = self._request("GET", f"/api/runs/{self.active_id}/artifact/sub/metrics.json")
        self.assertEqual(st_j, 200)
        self.assertIn("application/json", hdrs_j.get("content-type", ""))
        self.assertEqual(json.loads(body_j.decode("utf-8"))["pass"], 12)

        # Byte-range and HEAD on PNG artifact
        st_r, hdrs_r, body_r = self._request(
            "GET",
            f"/api/runs/{self.active_id}/artifact/sub/img.png",
            headers={"Range": "bytes=0-3"},
        )
        self.assertEqual(st_r, 206)
        self.assertEqual(body_r, b"\x89PNG")
        self.assertTrue(hdrs_r.get("content-range", "").startswith("bytes 0-3/"))

        st_h, _, body_h = self._request("HEAD", f"/api/runs/{self.active_id}/artifact/sub/img.png")
        self.assertEqual(st_h, 200)
        self.assertEqual(body_h, b"")

        # Missing artifact -> 404
        st_404, _ = self._get_json(f"/api/runs/{self.active_id}/artifact/missing.txt")
        self.assertEqual(st_404, 404)

        # Path traversal & symlink escapes MUST return 403 and never leak meta.json
        for bad_path in (
            f"/api/runs/{self.active_id}/artifact/../meta.json",
            f"/api/runs/{self.active_id}/artifact/%2e%2e/meta.json",
            f"/api/runs/{self.active_id}/artifact/%2e%2e%2fmeta.json",
            f"/api/runs/{self.active_id}/artifact/sub/../../meta.json",
            f"/api/runs/{self.active_id}/artifact/escape.json",
        ):
            bad_st, _, bad_body = self._request("GET", bad_path)
            self.assertEqual(bad_st, 403, f"Expected 403 for {bad_path}, got {bad_st}")
            self.assertNotIn(b"default_backend", bad_body)

    def test_run_id_validation_and_readonly_405(self) -> None:
        # Unsafe run IDs rejected with 403
        for bad_run in (
            "/api/runs/..",
            "/api/runs/%2e%2e",
            "/api/runs/foo%2fbar",
            "/api/runs/foo%5cbar",
        ):
            st, _, _ = self._request("GET", bad_run)
            self.assertEqual(st, 403, f"Expected 403 for {bad_run}, got {st}")

        # Well-formed nonexistent run ID -> 404
        st_404, _ = self._get_json("/api/runs/does-not-exist")
        self.assertEqual(st_404, 404)

        # Read-only by default: POST/PUT/PATCH/DELETE return 405
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            payload = json.dumps({"body": "@parser hi"}).encode("utf-8") if method == "POST" else None
            hdrs = {"Content-Type": "application/json", "Content-Length": str(len(payload))} if payload else {}
            st, resp_hdrs, _ = self._request(
                method,
                f"/api/runs/{self.active_id}/post",
                body=payload,
                headers=hdrs,
            )
            self.assertEqual(st, 405, f"Expected 405 on {method} when allow_steer=False, got {st}")
            self.assertEqual(resp_hdrs.get("allow"), "GET, HEAD")

    def test_steer_mode_post_updates_board_jsonl(self) -> None:
        srv = create_server(self.state_root, host="127.0.0.1", port=0, allow_steer=True)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            _, port = srv.server_address[:2]
            st_runs, runs_data = self._get_json("/api/runs", port=port)
            self.assertEqual(st_runs, 200)
            self.assertTrue(runs_data["allow_steer"])

            # 3-tier default sender -> 'user'
            body_bytes = json.dumps({"body": "@parser please check #2"}).encode("utf-8")
            st, _, raw = self._request(
                "POST",
                f"/api/runs/{self.active_id}/post",
                port=port,
                body=body_bytes,
                headers={"Content-Type": "application/json", "Content-Length": str(len(body_bytes))},
            )
            self.assertEqual(st, 201)
            entry = json.loads(raw.decode("utf-8"))["entry"]
            self.assertEqual(entry["seq"], 5)
            self.assertEqual(entry["from"], "user")
            self.assertEqual(entry["mentions"], ["parser"])
            self.assertEqual(entry["body"], "@parser please check #2")

            # Verify persisted in board.jsonl on disk
            disk_posts = board.read_posts(self.active_dir)
            self.assertEqual(len(disk_posts), 5)
            self.assertEqual(disk_posts[-1]["body"], "@parser please check #2")

            # 2-tier default sender -> 'coordinator'
            body2 = json.dumps({"body": "@worker-a wrap up"}).encode("utf-8")
            st2, _, raw2 = self._request(
                "POST",
                f"/api/runs/{self.done_id}/post",
                port=port,
                body=body2,
                headers={"Content-Type": "application/json", "Content-Length": str(len(body2))},
            )
            self.assertEqual(st2, 201)
            entry2 = json.loads(raw2.decode("utf-8"))["entry"]
            self.assertEqual(entry2["from"], "coordinator")
            self.assertEqual(entry2["mentions"], ["worker-a"])

            # Empty body rejected with 400
            empty_b = json.dumps({"body": "   "}).encode("utf-8")
            st_empty, _, _ = self._request(
                "POST",
                f"/api/runs/{self.active_id}/post",
                port=port,
                body=empty_b,
                headers={"Content-Type": "application/json", "Content-Length": str(len(empty_b))},
            )
            self.assertEqual(st_empty, 400)

            # PUT/DELETE remain 405 even when allow_steer=True
            st_del, _, _ = self._request("DELETE", f"/api/runs/{self.active_id}/post", port=port)
            self.assertEqual(st_del, 405)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=5)

    def test_serve_ui_prints_url_and_handles_interrupt(self) -> None:
        buf = io.StringIO()
        with mock.patch("swarm_cli.server.SwarmHTTPServer.serve_forever", side_effect=KeyboardInterrupt):
            with redirect_stdout(buf):
                serve_ui(self.state_root, host="127.0.0.1", port=0, open_browser=False)
        out = buf.getvalue()
        self.assertRegex(out, r"http://127\.0\.0\.1:\d+")
        self.assertIn("read-only", out)

    def test_cli_ui_subcommand_help_and_defaults(self) -> None:
        parser = cli.build_parser()
        ns = parser.parse_args(["ui"])
        self.assertEqual(ns.command, "ui")
        self.assertEqual(ns.host, "127.0.0.1")
        self.assertEqual(ns.port, 8766)
        self.assertFalse(ns.steer)
        self.assertFalse(ns.no_open)
        self.assertIsNone(ns.id)
        self.assertIsNone(ns.run)

        ns2 = parser.parse_args(["ui", "run-123", "--host", "0.0.0.0", "--port", "9000", "--steer", "--no-open"])
        self.assertEqual(ns2.id, "run-123")
        self.assertEqual(ns2.host, "0.0.0.0")
        self.assertEqual(ns2.port, 9000)
        self.assertTrue(ns2.steer)
        self.assertTrue(ns2.no_open)

        # CLI binary `swarm ui --help` exits 0 and shows flags
        swarm_bin = _SWARM_ROOT / "bin" / "swarm"
        proc = subprocess.run(
            [str(swarm_bin), "ui", "--help"],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for flag in ("--run", "--host", "--port", "--steer", "--no-open", "8766"):
            self.assertIn(flag, proc.stdout)

        # CLI `_cmd_ui` validates explicit run ID and forwards flags to serve_ui
        with mock.patch("swarm_cli.git_ops.swarm_state_root", return_value=self.state_root):
            with mock.patch("swarm_cli.server.serve_ui") as mock_serve:
                rc = cli.main(["ui", "--run", self.done_id, "--port", "8777", "--steer", "--no-open"])
                self.assertEqual(rc, 0)
                mock_serve.assert_called_once_with(
                    self.state_root,
                    initial_run_id=self.done_id,
                    host="127.0.0.1",
                    port=8777,
                    open_browser=False,
                    allow_steer=True,
                )

            err_buf = io.StringIO()
            with mock.patch("sys.stderr", err_buf):
                rc_missing = cli.main(["ui", "missing-run-id", "--no-open"])
            self.assertEqual(rc_missing, 2)
            self.assertIn("Run not found", err_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
