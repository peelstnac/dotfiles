"""Unit tests for the standalone live PDF watcher (`research/pdf_watch.py` and `lab pdf`)."""

from __future__ import annotations

import http.client
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from research.pdf_watch import create_pdf_server, is_complete_pdf, serve_pdf

REPO_ROOT = Path(__file__).resolve().parents[2]
LAB_BIN = REPO_ROOT / "research" / "bin" / "lab"


def _make_pdf(tag: str) -> bytes:
    """Build a minimal syntactically complete PDF payload carrying *tag*."""
    return (
        f"%PDF-1.4\n"
        f"% {tag}\n"
        f"1 0 obj\n<< /Type /Catalog >>\nendobj\n"
        f"trailer\n<< /Root 1 0 R >>\n"
        f"%%EOF\n"
    ).encode("ascii")


def _extract_inline_scripts(html_text: str) -> list[str]:
    return re.findall(r"<script[^>]*>(.*?)</script>", html_text, flags=re.DOTALL | re.IGNORECASE)


class TestIsCompletePdf(unittest.TestCase):
    def test_valid_and_invalid_payloads(self) -> None:
        self.assertTrue(is_complete_pdf(_make_pdf("v1")))
        self.assertTrue(is_complete_pdf(b"  \n\t" + _make_pdf("leading-ws")))
        self.assertTrue(is_complete_pdf(b"\xef\xbb\xbf" + _make_pdf("bom")))
        self.assertTrue(is_complete_pdf(b" \xef\xbb\xbf " + _make_pdf("ws-bom")))

        # Truncated mid-compile / short / empty / non-PDF
        self.assertFalse(is_complete_pdf(b""))
        self.assertFalse(is_complete_pdf(b"%PDF-1.4\n%%EOF"))  # len == 14 (< 16)
        self.assertFalse(is_complete_pdf(b"%PDF-1.4\ntruncated-mid-compile-bytes"))
        self.assertFalse(is_complete_pdf(b"not a pdf document at all\n%%EOF\n"))
        # %%EOF outside the trailing 2048-byte window
        self.assertFalse(is_complete_pdf(b"%PDF-1.4\n%%EOF\n" + (b"x" * 2100)))


class TestPdfWatchServer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.pdf_path = self.tmp / "paper.pdf"
        self.server = create_pdf_server(self.pdf_path, host="127.0.0.1", port=0, poll_interval=0.05)
        self.host, self.port = self.server.server_address[:2]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self._tmpdir.cleanup()

    def _request(self, method: str, path: str) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            conn.request(method, path)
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

    def _wait_for_status(self, predicate, timeout: float = 3.0) -> dict:
        deadline = time.monotonic() + timeout
        last: dict = {}
        while time.monotonic() < deadline:
            _, last = self._get_json("/status")
            if predicate(last):
                return last
            time.sleep(0.03)
        self.fail(f"Timed out waiting for status condition; last={last!r}")

    def test_missing_to_v1_truncated_mid_compile_and_v2_lifecycle(self) -> None:
        # 1. Initially missing PDF
        status, info = self._get_json("/status")
        self.assertEqual(status, 200)
        self.assertEqual(info["file"], "paper.pdf")
        self.assertEqual(Path(info["path"]), self.pdf_path.resolve())
        self.assertFalse(info["exists"])
        self.assertFalse(info["ready"])
        self.assertFalse(info["compiling"])
        self.assertEqual(info["version"], 0)
        self.assertEqual(info["size"], 0)
        self.assertIsNone(info["updated_at"])

        status_pdf, err = self._get_json("/file.pdf")
        self.assertEqual(status_pdf, 404)
        self.assertIn("error", err)

        # 2. Write valid v1 PDF
        v1 = _make_pdf("version-1-initial")
        self.pdf_path.write_bytes(v1)
        info1 = self._wait_for_status(lambda s: s["ready"] and s["version"] == 1)
        self.assertTrue(info1["exists"])
        self.assertFalse(info1["compiling"])
        self.assertEqual(info1["size"], len(v1))
        self.assertIsNotNone(info1["updated_at"])

        st, hdrs, body = self._request("GET", "/file.pdf?v=1")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("content-type"), "application/pdf")
        self.assertEqual(hdrs.get("cache-control"), "no-store")
        self.assertEqual(hdrs.get("etag"), '"v1"')
        self.assertEqual(body, v1)

        # HEAD /file.pdf works with empty body and matching headers
        st_h, hdrs_h, body_h = self._request("HEAD", "/file.pdf")
        self.assertEqual(st_h, 200)
        self.assertEqual(hdrs_h.get("content-type"), "application/pdf")
        self.assertEqual(hdrs_h.get("etag"), '"v1"')
        self.assertEqual(hdrs_h.get("content-length"), str(len(v1)))
        self.assertEqual(body_h, b"")

        # 3. Simulate mid-compile truncated write (pdflatex rewriting paper.pdf)
        self.pdf_path.write_bytes(b"%PDF-1.4\ntruncated")
        info_mid = self._wait_for_status(lambda s: s["compiling"])
        self.assertTrue(info_mid["exists"])
        self.assertTrue(info_mid["ready"])
        self.assertEqual(info_mid["version"], 1)
        self.assertEqual(info_mid["size"], len(v1))

        # /file.pdf MUST still serve intact last-known-good v1 bytes!
        st_mid, hdrs_mid, body_mid = self._request("GET", "/file.pdf")
        self.assertEqual(st_mid, 200)
        self.assertEqual(hdrs_mid.get("etag"), '"v1"')
        self.assertEqual(body_mid, v1)

        # 4. Recompiling identical bytes clears compiling without bumping version
        self.pdf_path.write_bytes(v1)
        info_same = self._wait_for_status(lambda s: not s["compiling"])
        self.assertEqual(info_same["version"], 1)

        # 5. Write complete v2 PDF -> version bumps to 2 and /file.pdf serves v2
        v2 = _make_pdf("version-2-updated-content-longer")
        self.pdf_path.write_bytes(v2)
        info2 = self._wait_for_status(lambda s: s["version"] == 2 and not s["compiling"])
        self.assertEqual(info2["size"], len(v2))

        st2, hdrs2, body2 = self._request("GET", "/file.pdf")
        self.assertEqual(st2, 200)
        self.assertEqual(hdrs2.get("etag"), '"v2"')
        self.assertEqual(body2, v2)

    def test_sse_events_initial_and_live_version_bump(self) -> None:
        v1 = _make_pdf("sse-v1")
        self.pdf_path.write_bytes(v1)
        self._wait_for_status(lambda s: s["version"] == 1)

        conn = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            conn.request("GET", "/events")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            headers = {k.lower(): v for k, v in resp.getheaders()}
            self.assertIn("text/event-stream", headers.get("content-type", ""))
            self.assertEqual(headers.get("cache-control"), "no-cache")
            self.assertEqual(headers.get("x-accel-buffering"), "no")

            def _read_sse_event() -> dict:
                while True:
                    line = resp.readline()
                    self.assertTrue(line, "SSE stream closed unexpectedly")
                    text = line.decode("utf-8").strip()
                    if text.startswith("data:"):
                        return json.loads(text[5:].strip())

            ev1 = _read_sse_event()
            self.assertEqual(ev1["version"], 1)
            self.assertTrue(ev1["ready"])

            # Trigger live v2 update while SSE client is listening
            v2 = _make_pdf("sse-v2-with-more-bytes")
            self.pdf_path.write_bytes(v2)

            ev2 = _read_sse_event()
            self.assertEqual(ev2["version"], 2)
            self.assertFalse(ev2["compiling"])
            self.assertEqual(ev2["size"], len(v2))
        finally:
            conn.close()

    def test_html_viewer_offline_security_and_js_syntax(self) -> None:
        status, headers, body = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("content-type", ""))
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(headers.get("x-frame-options"), "SAMEORIGIN")
        self.assertIn("default-src 'self'", headers.get("content-security-policy", ""))

        html_text = body.decode("utf-8")
        # Zero external URLs (100% offline)
        self.assertEqual(re.findall(r"https?://", html_text), [])
        for hook in ("paper.pdf", "Pause", "Reload", "Raw PDF", "/events", "/status", "/file.pdf", "#view=FitH"):
            self.assertIn(hook, html_text)

        # Inline JS syntax validation via `node --check` + in-flight load dedupe check
        scripts = _extract_inline_scripts(html_text)
        self.assertEqual(len(scripts), 1)
        self.assertIn("v === loading", scripts[0])
        self.assertIn("f.onerror", scripts[0])
        node_bin = shutil.which("node")
        if node_bin:
            js_file = self.tmp / "viewer_check.js"
            js_file.write_text(scripts[0], encoding="utf-8")
            proc = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, f"node --check failed:\n{proc.stderr}")

        # Non-GET/HEAD -> 405
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            st, hdrs, _ = self._request(method, "/")
            self.assertEqual(st, 405, f"Expected 405 for {method}")
            self.assertEqual(hdrs.get("allow"), "GET, HEAD")

        # Unknown / traversal paths -> 404 (single-file surface only)
        for bad_path in ("/other.pdf", "/../etc/passwd", "/%2e%2e/etc/passwd", "/index.html", "/api/status"):
            st, data = self._get_json(bad_path)
            self.assertEqual(st, 404, f"Expected 404 for {bad_path}, got {st}")
            self.assertIn("error", data)

    def test_html_escapes_special_filename(self) -> None:
        weird_pdf = self.tmp / 'a"<script>.pdf'
        srv = create_pdf_server(weird_pdf, host="127.0.0.1", port=0, poll_interval=0.1)
        try:
            host, port = srv.server_address[:2]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            conn = http.client.HTTPConnection(host, port, timeout=5)
            try:
                conn.request("GET", "/")
                resp = conn.getresponse()
                text = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                self.assertNotIn('a"<script>.pdf', text)
                self.assertIn("a&quot;&lt;script&gt;.pdf", text)
            finally:
                conn.close()
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=5)


class TestServePdfAndStandaloneCLI(unittest.TestCase):
    def test_serve_pdf_output_rex_forward_and_interrupt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdf = Path(td) / "draft.pdf"
            buf = io.StringIO()
            clean_env = {k: v for k, v in os.environ.items() if k not in ("REX_SESSION_ID", "REX_BLOCK_ID")}
            with (
                mock.patch.dict(os.environ, clean_env, clear=True),
                mock.patch("research.pdf_watch.PdfWatchServer.serve_forever", side_effect=KeyboardInterrupt),
                mock.patch("research.pdf_watch.shutil.which", return_value="/usr/local/bin/rex"),
                mock.patch(
                    "research.pdf_watch.subprocess.run",
                    return_value=subprocess.CompletedProcess(["rex"], 0, "", ""),
                ) as run_mock,
                mock.patch("research.pdf_watch.webbrowser.open") as open_mock,
            ):
                with redirect_stdout(buf):
                    # Explicit --rex forces rex forward open even with --no-open and no REX_* env vars
                    serve_pdf(pdf, host="127.0.0.1", port=0, open_browser=False, rex_forward=True)

            out = buf.getvalue()
            self.assertIn(f"Watching: {pdf.resolve()}", out)
            self.assertRegex(out, r"Local URL: http://127\.0\.0\.1:\d+/")
            self.assertRegex(out, r"Remote:\s+rex forward open \d+\s+\(or ssh -L \d+:localhost:\d+ <host>\)")
            run_mock.assert_called_once()
            cmd = run_mock.call_args[0][0]
            self.assertEqual(cmd[:3], ["/usr/local/bin/rex", "forward", "open"])
            self.assertTrue(cmd[3].isdigit())
            open_mock.assert_not_called()

    def test_serve_pdf_rex_autodetect_fallback_and_no_open(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdf = Path(td) / "draft.pdf"
            base_env = {k: v for k, v in os.environ.items() if k not in ("REX_SESSION_ID", "REX_BLOCK_ID")}

            # 1. REX_SESSION_ID + mocked rex + open_browser=True -> auto-invokes rex forward open
            with (
                mock.patch.dict(os.environ, {**base_env, "REX_SESSION_ID": "sess-123"}, clear=True),
                mock.patch("research.pdf_watch.PdfWatchServer.serve_forever", side_effect=KeyboardInterrupt),
                mock.patch("research.pdf_watch.shutil.which", return_value="/usr/local/bin/rex"),
                mock.patch(
                    "research.pdf_watch.subprocess.run",
                    return_value=subprocess.CompletedProcess(["rex"], 0, "", ""),
                ) as run_mock,
                mock.patch("research.pdf_watch.webbrowser.open") as open_mock,
                redirect_stdout(io.StringIO()),
            ):
                serve_pdf(pdf, host="127.0.0.1", port=0, open_browser=True, rex_forward=False)
            run_mock.assert_called_once()
            self.assertEqual(run_mock.call_args[0][0][:3], ["/usr/local/bin/rex", "forward", "open"])
            open_mock.assert_not_called()

            # 2. REX_BLOCK_ID + rex failure -> non-fatal note + falls back cleanly to webbrowser.open
            buf_fail = io.StringIO()
            with (
                mock.patch.dict(os.environ, {**base_env, "REX_BLOCK_ID": "blk-9"}, clear=True),
                mock.patch("research.pdf_watch.PdfWatchServer.serve_forever", side_effect=KeyboardInterrupt),
                mock.patch("research.pdf_watch.shutil.which", return_value="/usr/local/bin/rex"),
                mock.patch(
                    "research.pdf_watch.subprocess.run",
                    return_value=subprocess.CompletedProcess(["rex"], 1, "", "not connected"),
                ) as run_fail,
                mock.patch("research.pdf_watch.webbrowser.open") as open_fail,
                redirect_stdout(buf_fail),
            ):
                serve_pdf(pdf, host="127.0.0.1", port=0, open_browser=True, rex_forward=False)
            run_fail.assert_called_once()
            open_fail.assert_called_once()
            self.assertIn("not connected", buf_fail.getvalue())

            # 3. REX_SESSION_ID + open_browser=False (--no-open) -> skips both rex and browser
            with (
                mock.patch.dict(os.environ, {**base_env, "REX_SESSION_ID": "sess-123"}, clear=True),
                mock.patch("research.pdf_watch.PdfWatchServer.serve_forever", side_effect=KeyboardInterrupt),
                mock.patch("research.pdf_watch.shutil.which", return_value="/usr/local/bin/rex"),
                mock.patch("research.pdf_watch.subprocess.run") as run_skip,
                mock.patch("research.pdf_watch.webbrowser.open") as open_skip,
                redirect_stdout(io.StringIO()),
            ):
                serve_pdf(pdf, host="127.0.0.1", port=0, open_browser=False, rex_forward=False)
            run_skip.assert_not_called()
            open_skip.assert_not_called()

            # 4. Outside Rex + open_browser=True -> does not call rex, opens browser
            with (
                mock.patch.dict(os.environ, base_env, clear=True),
                mock.patch("research.pdf_watch.PdfWatchServer.serve_forever", side_effect=KeyboardInterrupt),
                mock.patch("research.pdf_watch.shutil.which", return_value="/usr/local/bin/rex"),
                mock.patch("research.pdf_watch.subprocess.run") as run_local,
                mock.patch("research.pdf_watch.webbrowser.open") as open_local,
                redirect_stdout(io.StringIO()),
            ):
                serve_pdf(pdf, host="127.0.0.1", port=0, open_browser=True, rex_forward=False)
            run_local.assert_not_called()
            open_local.assert_called_once()

    def test_serve_pdf_rejects_directory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                create_pdf_server(Path(td), host="127.0.0.1", port=0)

    def test_standalone_cli_help_from_tmp_and_lazy_import(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(LAB_BIN), "pdf", "--help"],
            cwd="/tmp",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for flag in ("--host", "--port", "--no-open", "--rex"):
            self.assertIn(flag, proc.stdout)

        # Importing research.cli must NOT eagerly import research.pdf_watch
        lazy_check = subprocess.run(
            [
                sys.executable,
                "-W",
                "error",
                "-c",
                "import sys, research.cli; assert 'research.pdf_watch' not in sys.modules",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(lazy_check.returncode, 0, lazy_check.stderr)


if __name__ == "__main__":
    unittest.main()
