"""Unit tests for the read-only `lab ui` HTTP viewer (`research/server.py`)."""

from __future__ import annotations

import http.client
import io
import json
import os
import re
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from research.server import create_server, serve_ui
from research.store import (
    append_decision,
    create_experiment,
    init_project,
    invalidate_experiment,
    set_env_capability,
    update_experiment,
)


class TestLabViewerServer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.env_file = self.tmp / "env.json"
        self._old_env = os.environ.get("RESEARCH_ENV_FILE")
        os.environ["RESEARCH_ENV_FILE"] = str(self.env_file)

        self.root = init_project(cwd=self.tmp, target_dir=self.tmp / ".research", link_git=False)
        (self.root / "charter.md").write_text(
            "# Charter\n\nEvaluate retrieval latency and accuracy.\n",
            encoding="utf-8",
        )
        append_decision(self.root, "eval", "Always report mean +- std across seeds.")
        set_env_capability(
            "compute",
            status="LOCKED",
            skill="demo-slurm",
            cost_gate="> 2 GPU-hours",
            environment="local-test",
            path=self.env_file,
        )

        # EXP-001: baseline seed 1, rich with notes, git.patch, curves, samples, table, artifacts
        exp1 = create_experiment(
            self.root,
            "Baseline run seed 1",
            thread="retrieval",
            status="done",
            tier="ablation",
            decision_rule="Establish baseline acc on gsm8k",
            host="gpu-node-01",
            output_dir="gpu-node-01:/ssd1/runs/exp1",
            params={"method": "baseline", "dataset": "gsm8k", "seed": 1, "lr": 1e-3},
            metrics={"acc": 0.70, "loss": 0.42},
            notes="# Notes\n\nBaseline looked steady.\n",
            capture_git=False,
        )
        update_experiment(
            self.root,
            exp1["id"],
            fields={"verdict": "supports", "takeaway": "Solid baseline at 0.70"},
            live={"step": 100, "gpu_util": 92},
        )
        exp1_dir = Path(exp1["dir"])
        (exp1_dir / "git.patch").write_text(
            "diff --git a/train.py b/train.py\n@@ -1 +1 @@\n-lr = 1e-4\n+lr = 1e-3\n",
            encoding="utf-8",
        )
        (exp1_dir / "curves.jsonl").write_text(
            '\n{"step": 1, "loss": 0.90, "acc": 0.50}\n'
            'not-valid-json-line\n'
            '   \n'
            '{"step": 2, "loss": 0.42, "acc": 0.70}\n',
            encoding="utf-8",
        )
        (exp1_dir / "samples.jsonl").write_text(
            '{"id": "s1", "input": "2+2?", "baseline": "5", "output": "4", "ref": "4", "score": 1.0, "tags": ["win"]}\n'
            '{broken json\n'
            '{"id": "s2", "input": "3+3?", "baseline": "6", "output": "7", "ref": "6", "score": 0.0, "tags": ["regression"]}\n',
            encoding="utf-8",
        )
        (exp1_dir / "table.csv").write_text(
            "split,acc,latency_ms\nval,0.70,12.4\ntest,0.68,12.8\n",
            encoding="utf-8",
        )
        artifacts = exp1_dir / "artifacts"
        (artifacts / "sub").mkdir(parents=True, exist_ok=True)
        (artifacts / "plot.svg").write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"></svg>',
            encoding="utf-8",
        )
        (artifacts / "sub" / "img.png").write_bytes(b"\x89PNG\r\n\x1a\nfake-png-bytes")
        (artifacts / "chart.vl.json").write_text(
            json.dumps(
                {
                    "mark": "bar",
                    "data": {"values": [{"x": "a", "y": 1}, {"x": "b", "y": 2}]},
                    "encoding": {"x": {"field": "x"}, "y": {"field": "y"}},
                }
            ),
            encoding="utf-8",
        )
        (artifacts / "grid.json").write_text(
            json.dumps({"columns": 2, "items": [{"path": "sub/img.png", "caption": "Sample Grid"}]}),
            encoding="utf-8",
        )

        # Create symlink escaping artifacts/ to verify symlink traversal protection
        self.escape_symlink = artifacts / "escape.json"
        self.escape_symlink.symlink_to(exp1_dir / "exp.json")

        # EXP-002: baseline seed 2
        create_experiment(
            self.root,
            "Baseline run seed 2",
            thread="retrieval",
            parent="EXP-001",
            status="done",
            tier="ablation",
            params={"method": "baseline", "dataset": "gsm8k", "seed": 2, "lr": 1e-3},
            metrics={"acc": 0.72, "loss": 0.40},
            capture_git=False,
        )

        # EXP-003..005: candidate method with 3 seeds (uneven n=3 vs baseline n=2!)
        for seed, acc in ((1, 0.78), (2, 0.80), (3, 0.79)):
            create_experiment(
                self.root,
                f"Candidate seed {seed}",
                thread="retrieval",
                parent="EXP-001",
                status="done",
                tier="claim",
                params={"method": "rerank", "dataset": "gsm8k", "seed": seed, "lr": 5e-4},
                metrics={"acc": acc, "loss": 0.31},
                capture_git=False,
            )

        # EXP-006: invalidated run (should be excluded by default in /api/table)
        exp_inv = create_experiment(
            self.root,
            "Leaky eval run",
            thread="retrieval",
            status="done",
            params={"method": "rerank", "dataset": "gsm8k", "seed": 99},
            metrics={"acc": 0.99},
            capture_git=False,
        )
        invalidate_experiment(
            self.root,
            exp_inv["id"],
            reason="Test set leaked into prompt",
            superseded_by="EXP-003",
        )

        self.server = create_server(self.root, host="127.0.0.1", port=0)
        self.host, self.port = self.server.server_address[:2]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        if self._old_env is None:
            os.environ.pop("RESEARCH_ENV_FILE", None)
        else:
            os.environ["RESEARCH_ENV_FILE"] = self._old_env
        self._tmpdir.cleanup()

    def _request(
        self,
        method: str,
        path: str,
        req_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            conn.request(method, path, headers=req_headers or {})
            resp = conn.getresponse()
            body = resp.read()
            headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, headers, body
        finally:
            conn.close()

    def _get_json(self, path: str) -> tuple[int, dict]:
        status, headers, body = self._request("GET", path)
        self.assertIn("application/json", headers.get("content-type", ""))
        return status, json.loads(body.decode("utf-8"))

    def test_index_html_offline_and_hooks(self) -> None:
        status, headers, body = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("content-type", ""))
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertIn("default-src 'self'", headers.get("content-security-policy", ""))

        html = body.decode("utf-8")
        # Core views & primitives present
        for hook in (
            "By Date",
            "By Topic",
            "Registry &amp; Pivot",
            "Lineage Tree",
            "Context &amp; Worktrees",
            "curves.jsonl",
            "samples.jsonl",
            "table.csv",
            "Media Grid",
            "Figure Gallery",
            "Compare Slider",
            "Sync Play",
            "Log X",
            "[prunable]",
            "Output Dir",
            "Copy LaTeX",
            "Copy Markdown",
            "/api/table",
        ):
            self.assertIn(hook, html)

        # Strictly offline: no external CDN/script/stylesheet/font URLs
        urls = re.findall(r"https?://[^\s\"'<>]+", html)
        external = [u for u in urls if u != "http://www.w3.org/2000/svg"]
        self.assertEqual(external, [], f"Unexpected external URLs in index.html: {external}")

    def test_api_overview(self) -> None:
        status, data = self._get_json("/api/overview")
        self.assertEqual(status, 200)
        self.assertEqual(Path(data["root"]).resolve(), self.root.resolve())
        self.assertEqual(Path(data["env_path"]).resolve(), self.env_file.resolve())
        self.assertEqual(data["env"]["capabilities"]["compute"]["status"], "LOCKED")
        self.assertIn("Evaluate retrieval latency", data["charter_md"])
        self.assertIn("Always report mean +- std", data["decisions_md"])
        self.assertIsInstance(data["worktrees"], list)
        self.assertEqual(data["counts_by_status"].get("done"), 5)
        self.assertEqual(data["counts_by_status"].get("invalidated"), 1)
        self.assertIn("retrieval", data["threads"])

    def test_api_experiments_list_and_detail(self) -> None:
        status, data = self._get_json("/api/experiments")
        self.assertEqual(status, 200)
        exps = data["experiments"]
        self.assertEqual(len(exps), 6)
        self.assertEqual(exps[0]["id"], "EXP-001")
        self.assertTrue(exps[0]["has_curves"])
        self.assertTrue(exps[0]["has_samples"])
        self.assertTrue(exps[0]["has_table"])

        # Full detail endpoint
        status, detail = self._get_json("/api/experiments/EXP-001")
        self.assertEqual(status, 200)
        self.assertEqual(detail["id"], "EXP-001")
        self.assertIn("Baseline looked steady.", detail["notes_md"])
        self.assertIn("+lr = 1e-3", detail["git_patch"])
        self.assertEqual(detail["grid_manifest"]["columns"], 2)
        self.assertEqual(detail["live"]["step"], 100)
        self.assertEqual(detail["host"], "gpu-node-01")
        self.assertEqual(detail["output_dir"], "gpu-node-01:/ssd1/runs/exp1")

        # Normalized shorthand ID works too
        status2, detail2 = self._get_json("/api/experiments/1")
        self.assertEqual(status2, 200)
        self.assertEqual(detail2["id"], "EXP-001")

        # Experiment without notes/patch/grid returns empty/null cleanly
        status3, detail3 = self._get_json("/api/experiments/EXP-002")
        self.assertEqual(status3, 200)
        self.assertEqual(detail3["notes_md"], "")
        self.assertEqual(detail3["git_patch"], "")
        self.assertIsNone(detail3["grid_manifest"])

    def test_api_curves_samples_table_primitives(self) -> None:
        status, curves = self._get_json("/api/experiments/EXP-001/curves")
        self.assertEqual(status, 200)
        self.assertEqual(len(curves["rows"]), 2)
        self.assertEqual(curves["rows"][0]["step"], 1)
        self.assertEqual(curves["rows"][1]["acc"], 0.70)

        status, empty_curves = self._get_json("/api/experiments/EXP-002/curves")
        self.assertEqual(status, 200)
        self.assertEqual(empty_curves["rows"], [])

        status, samples = self._get_json("/api/experiments/EXP-001/samples")
        self.assertEqual(status, 200)
        self.assertEqual(len(samples["rows"]), 2)
        self.assertEqual(samples["rows"][0]["id"], "s1")
        self.assertEqual(samples["rows"][1]["tags"], ["regression"])

        status, empty_samples = self._get_json("/api/experiments/EXP-002/samples")
        self.assertEqual(status, 200)
        self.assertEqual(empty_samples["rows"], [])

        status, tbl = self._get_json("/api/experiments/EXP-001/table")
        self.assertEqual(status, 200)
        self.assertEqual(tbl["headers"], ["split", "acc", "latency_ms"])
        self.assertEqual(tbl["rows"], [["val", "0.70", "12.4"], ["test", "0.68", "12.8"]])

        status, empty_tbl = self._get_json("/api/experiments/EXP-002/table")
        self.assertEqual(status, 200)
        self.assertEqual(empty_tbl, {"headers": [], "rows": []})

    def test_api_table_pivot_delta_warnings_and_latex(self) -> None:
        # Pivot with uneven seeds (n=2 vs n=3) and delta_vs
        qs = urlencode(
            {
                "thread": "retrieval",
                "rows": "method",
                "cols": "dataset",
                "val": "acc:mean_std",
                "delta_vs": "method=baseline",
            }
        )
        status, data = self._get_json(f"/api/table?{qs}")
        self.assertEqual(status, 200)
        for key in ("headers", "rows", "warnings", "meta", "markdown", "latex", "csv"):
            self.assertIn(key, data)
        self.assertGreaterEqual(len(data["rows"]), 2)
        # Uneven seed count warning surfaced
        self.assertTrue(data["warnings"], "Expected uneven-seed warning in /api/table")
        # Invalidated EXP-006 (acc=0.99) excluded by default
        self.assertNotIn("0.99", data["markdown"])
        # LaTeX export present
        self.assertIn("\\begin{tabular}", data["latex"])
        self.assertIn("rerank", data["latex"])

        # Include invalidated runs explicitly
        status_inc, data_inc = self._get_json("/api/table?include_invalidated=true")
        self.assertEqual(status_inc, 200)
        self.assertIn("EXP-006", data_inc["markdown"])

        # Invalid limit parameter -> 400 JSON
        status_bad, err = self._get_json("/api/table?limit=notanint")
        self.assertEqual(status_bad, 400)
        self.assertIn("error", err)

    def test_artifact_serving_and_path_traversal_protection(self) -> None:
        # Valid SVG artifact
        status, headers, body = self._request("GET", "/api/experiments/EXP-001/artifact/plot.svg")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-type"), "image/svg+xml")
        self.assertIn(b"<svg", body)

        # Valid nested PNG artifact + HTTP byte-range support (for video scrubbing)
        status, headers, body = self._request("GET", "/api/experiments/EXP-001/artifact/sub/img.png")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("content-type"), "image/png")
        self.assertEqual(headers.get("accept-ranges"), "bytes")
        self.assertTrue(body.startswith(b"\x89PNG"))

        status_r, headers_r, body_r = self._request(
            "GET",
            "/api/experiments/EXP-001/artifact/sub/img.png",
            req_headers={"Range": "bytes=0-3"},
        )
        self.assertEqual(status_r, 206)
        self.assertEqual(body_r, b"\x89PNG")
        self.assertEqual(headers_r.get("content-range"), f"bytes 0-3/{len(body)}")

        status_416, _, _ = self._request(
            "GET",
            "/api/experiments/EXP-001/artifact/sub/img.png",
            req_headers={"Range": "bytes=9999-10000"},
        )
        self.assertEqual(status_416, 416)

        # Valid Vega-Lite JSON artifact
        status, headers, body = self._request("GET", "/api/experiments/EXP-001/artifact/chart.vl.json")
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers.get("content-type", ""))
        self.assertEqual(json.loads(body.decode("utf-8"))["mark"], "bar")

        # Missing artifact inside artifacts/ -> 404
        status, err = self._get_json("/api/experiments/EXP-001/artifact/does-not-exist.png")
        self.assertEqual(status, 404)
        self.assertIn("error", err)

        # Path traversal attacks MUST be rejected with 403 or 404 (never 200!)
        traversal_paths = [
            "/api/experiments/EXP-001/artifact/../exp.json",
            "/api/experiments/EXP-001/artifact/%2e%2e/exp.json",
            "/api/experiments/EXP-001/artifact/%2e%2e%2fexp.json",
            "/api/experiments/EXP-001/artifact/sub/../../exp.json",
            "/api/experiments/EXP-001/artifact/escape.json",  # symlink outside artifacts/
        ]
        for bad_path in traversal_paths:
            status, _, body = self._request("GET", bad_path)
            self.assertIn(
                status,
                (403, 404),
                f"Path traversal was not blocked for {bad_path}: status={status}",
            )
            self.assertNotIn(b"Baseline run seed 1", body)

    def test_unknown_experiment_and_readonly_methods(self) -> None:
        for path in (
            "/api/experiments/EXP-999",
            "/api/experiments/EXP-999/curves",
            "/api/experiments/EXP-999/samples",
            "/api/experiments/EXP-999/table",
            "/api/experiments/EXP-999/artifact/plot.svg",
            "/api/experiments/%2e%2e",
            "/api/unknown",
        ):
            status, data = self._get_json(path)
            self.assertEqual(status, 404, f"Expected 404 for {path}, got {status}")
            self.assertIn("error", data)

        # Read-only: reject mutations with 405
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            status, headers, _ = self._request(method, "/api/experiments")
            self.assertEqual(status, 405)
            self.assertEqual(headers.get("allow"), "GET")

    def test_serve_ui_prints_url_and_handles_interrupt(self) -> None:
        buf = io.StringIO()
        with mock.patch("research.server.LabHTTPServer.serve_forever", side_effect=KeyboardInterrupt):
            with redirect_stdout(buf):
                serve_ui(self.root, host="127.0.0.1", port=0, open_browser=False)
        out = buf.getvalue()
        self.assertRegex(out, r"http://127\.0\.0\.1:\d+")


if __name__ == "__main__":
    unittest.main()
