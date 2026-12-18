"""Minimal zero-dependency live PDF watcher server (`lab pdf`).

Python 3.9-3.15 stdlib only. Watches a single PDF file with LaTeX-safe
%PDF-...%%EOF validation and last-known-good caching, serving an offline
live preview over HTTP + SSE.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import shutil
import stat
import subprocess
import threading
import webbrowser
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

_SAFE_DISP_RE = re.compile(r"[^A-Za-z0-9._-]")
_CSP = (
    "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "frame-src 'self'; connect-src 'self'; object-src 'self'; base-uri 'self'"
)


def is_complete_pdf(data: bytes) -> bool:
    """Return True iff *data* looks like a completely written PDF file."""
    if len(data) < 16:
        return False
    head = data[:32].lstrip(b" \t\r\n")
    if head.startswith(b"\xef\xbb\xbf"):
        head = head[3:].lstrip(b" \t\r\n")
    return head.startswith(b"%PDF-") and b"%%EOF" in data[-2048:]


@dataclass(frozen=True)
class PdfState:
    """Immutable status snapshot for the watched PDF."""

    file: str
    path: str
    exists: bool = False
    ready: bool = False
    compiling: bool = False
    version: int = 0
    size: int = 0
    updated_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class PdfWatcher:
    """Thread-safe poller that caches the last-known-good PDF bytes."""

    def __init__(self, pdf_path: Path | str, *, poll_interval: float = 0.35) -> None:
        raw = Path(pdf_path).expanduser()
        if raw.is_dir():
            raise ValueError(f"Expected a PDF file path, got directory: {raw.resolve()}")
        self.path = raw.parent.resolve() / raw.name
        self.poll_interval = max(0.02, float(poll_interval))
        self._poll_lock = threading.Lock()
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._state = PdfState(file=self.path.name, path=str(self.path))
        self._last_good: bytes | None = None
        self._last_sha: str | None = None
        self._last_fp: tuple[int, int, int, int] | None = None
        self._seq = 0
        self._thread: threading.Thread | None = None
        self.poll()

    def _update(self, **changes: Any) -> PdfState:
        nxt = replace(self._state, **changes)
        if nxt != self._state:
            self._state = nxt
            self._seq += 1
            self._cond.notify_all()
        return self._state

    def poll(self) -> PdfState:
        """Inspect disk once and update the last-known-good PDF cache safely."""
        if self._stop.is_set():
            return self.snapshot()[0]
        with self._poll_lock:
            try:
                st = self.path.stat()
            except OSError:
                with self._cond:
                    self._last_fp = None
                    return self._update(exists=False, ready=self._last_good is not None, compiling=False)
            if not stat.S_ISREG(st.st_mode):
                return self.snapshot()[0]
            fp = (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
            if fp == self._last_fp:
                return self.snapshot()[0]
            try:
                data = self.path.read_bytes()
            except OSError:
                return self.snapshot()[0]
            if len(data) == st.st_size:
                self._last_fp = fp
            complete = is_complete_pdf(data)
            sha = hashlib.sha256(data).hexdigest() if complete else None
            with self._cond:
                if complete and sha != self._last_sha:
                    self._last_good = data
                    self._last_sha = sha
                    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    return self._update(
                        exists=True, ready=True, compiling=False,
                        version=self._state.version + 1, size=len(data), updated_at=now,
                    )
                return self._update(exists=True, ready=self._last_good is not None, compiling=not complete)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name=f"pdf-watch-{self.path.name}", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self.poll_interval):
            self.poll()

    def stop(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    def snapshot(self) -> tuple[PdfState, int]:
        with self._cond:
            return self._state, self._seq

    def get_pdf(self) -> tuple[bytes | None, PdfState]:
        with self._cond:
            return self._last_good, self._state

    def wait_for_change(self, last_seq: int, timeout: float = 15.0) -> tuple[PdfState, int, bool]:
        with self._cond:
            if self._seq == last_seq and not self._stop.is_set():
                self._cond.wait(timeout=timeout)
            return self._state, self._seq, self._seq != last_seq


_HTML_TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>__FILENAME__ — lab pdf</title><style>
*{box-sizing:border-box}html,body{margin:0;height:100%;background:#181a20;color:#e6e8ef;font:13px/1.3 ui-sans-serif,system-ui,sans-serif}
body{display:flex;flex-direction:column;overflow:hidden}
header{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:6px 12px;background:#20232b;border-bottom:1px solid #2e3340;min-height:40px}
.g{display:flex;align-items:center;gap:8px;min-width:0}.name{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pill{padding:2px 8px;border-radius:999px;font-size:11px;font-weight:600;white-space:nowrap}
.pill.live{background:#163827;color:#6ee7b7}.pill.compiling{background:#3d2f12;color:#fcd34d}
.pill.waiting{background:#2b303d;color:#a0a8bd}.pill.paused{background:#2d2640;color:#c4b5fd}
.meta{color:#9aa2b6;font:12px/1 ui-monospace,SFMono-Regular,Menlo,monospace;white-space:nowrap}
.btn{background:#2a2f3c;color:#e6e8ef;border:1px solid #3a4152;border-radius:5px;padding:4px 9px;font:12px/1.2 inherit;cursor:pointer;text-decoration:none;white-space:nowrap}
.btn:hover{background:#343a4a}.stage{position:relative;flex:1;background:#12141a;overflow:hidden}
.frame{position:absolute;inset:0;width:100%;height:100%;border:0;opacity:0;pointer-events:none;z-index:1}
.frame.active{opacity:1;pointer-events:auto;z-index:2}
.empty{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;color:#9aa2b6;font-size:15px;z-index:3}.empty[hidden]{display:none}
</style></head><body>
<header>
  <div class="g"><span class="name">__FILENAME__</span><span id="pill" class="pill waiting">Waiting for PDF…</span><span id="meta" class="meta">#0</span></div>
  <div class="g"><button id="pause" type="button" class="btn">Pause</button><button id="reload" type="button" class="btn">Reload</button><a id="raw" class="btn" href="/file.pdf" target="_blank" rel="noopener">Raw PDF</a></div>
</header>
<main class="stage"><div id="empty" class="empty">Waiting for PDF…</div><iframe id="f0" class="frame" title="PDF view A"></iframe><iframe id="f1" class="frame" title="PDF view B"></iframe></main>
<script>
(() => {
  const $ = (id) => document.getElementById(id);
  const pill = $("pill"), meta = $("meta"), pauseBtn = $("pause"), reloadBtn = $("reload"), raw = $("raw"), empty = $("empty");
  const frames = [$("f0"), $("f1")];
  let active = 0, shown = 0, loading = 0, token = 0, latest = null, paused = false, pollId = null;
  const fmt = (iso) => { if (!iso) return ""; const d = new Date(iso); return Number.isNaN(d.getTime()) ? iso : d.toLocaleTimeString([], { hour12: false }); };
  function load(v, force) {
    if (!v || (!force && (v === shown || v === loading))) return;
    const next = 1 - active, f = frames[next], tok = ++token;
    loading = v;
    f.onload = () => {
      if (tok !== token) return;
      frames[active].classList.remove("active");
      f.classList.add("active");
      active = next; shown = v; loading = 0; empty.hidden = true;
    };
    f.onerror = () => {
      if (tok === token) loading = 0;
    };
    f.src = "/file.pdf?v=" + v + (force ? "&t=" + Date.now() : "") + "#view=FitH";
  }
  function apply(s) {
    latest = s;
    const [label, cls] = paused ? ["Paused", "paused"] : s.compiling ? ["Compiling\u2026", "compiling"] : !s.ready ? ["Waiting for PDF\u2026", "waiting"] : ["Live", "live"];
    pill.textContent = label; pill.className = "pill " + cls;
    const ts = fmt(s.updated_at);
    meta.textContent = "#" + s.version + (ts ? " \u00b7 " + ts : "");
    raw.href = s.ready ? "/file.pdf?v=" + s.version : "/file.pdf";
    if (shown === 0) empty.textContent = s.compiling ? "Compiling\u2026" : "Waiting for PDF\u2026";
    if (!paused && s.ready && s.version !== shown && s.version !== loading) load(s.version, false);
  }
  const fetchStatus = () => fetch("/status", { cache: "no-store" }).then((r) => (r.ok ? r.json() : null)).then((s) => { if (s) apply(s); }).catch(() => {});
  const startPoll = () => { if (pollId === null) { fetchStatus(); pollId = setInterval(fetchStatus, 1000); } };
  const stopPoll = () => { if (pollId !== null) { clearInterval(pollId); pollId = null; } };
  pauseBtn.addEventListener("click", () => { paused = !paused; pauseBtn.textContent = paused ? "Resume" : "Pause"; if (latest) apply(latest); });
  reloadBtn.addEventListener("click", () => { if (latest && latest.ready) load(latest.version, true); else fetchStatus(); });
  if (typeof EventSource !== "undefined") {
    const es = new EventSource("/events");
    es.onopen = stopPoll;
    es.onmessage = (ev) => { stopPoll(); try { apply(JSON.parse(ev.data)); } catch (_) {} };
    es.onerror = startPoll;
  } else { startPoll(); }
  fetchStatus();
})();
</script></body></html>
"""


class PdfWatchServer(ThreadingHTTPServer):
    """ThreadingHTTPServer paired with a background PdfWatcher."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], watcher: PdfWatcher, *, quiet: bool = True) -> None:
        self.watcher = watcher
        self.quiet = quiet
        super().__init__(server_address, PdfWatchHandler)
        self.watcher.start()

    def shutdown(self) -> None:
        self.watcher.stop()
        super().shutdown()

    def server_close(self) -> None:
        self.watcher.stop()
        super().server_close()


class PdfWatchHandler(BaseHTTPRequestHandler):
    """Strict GET/HEAD-only single-PDF HTTP + SSE request handler."""

    server: PdfWatchServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if not getattr(self.server, "quiet", True):
            super().log_message(format, *args)

    def _send(self, status: int, body: bytes, ctype: str, *, head_only: bool = False, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        for k, v in (
            ("Content-Type", ctype), ("Content-Length", str(len(body))), ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "SAMEORIGIN"), ("Referrer-Policy", "no-referrer"),
        ):
            self.send_header(k, v)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if not head_only:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass

    def _json(self, status: int, payload: Any, *, head_only: bool = False, extra: dict[str, str] | None = None) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", head_only=head_only, extra=extra)

    def _method_not_allowed(self) -> None:
        self._json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed; lab pdf server is strictly read-only"}, extra={"Allow": "GET, HEAD"})

    do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _method_not_allowed

    def do_GET(self) -> None:  # noqa: N802
        self._handle_read(head_only=False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle_read(head_only=True)

    def _handle_read(self, *, head_only: bool) -> None:
        route = urlsplit(self.path).path
        watcher = self.server.watcher
        if route == "/":
            page = _HTML_TEMPLATE.replace("__FILENAME__", html.escape(watcher.path.name, quote=True)).encode("utf-8")
            self._send(HTTPStatus.OK, page, "text/html; charset=utf-8", head_only=head_only, extra={"Content-Security-Policy": _CSP})
        elif route == "/status":
            watcher.poll()
            self._json(HTTPStatus.OK, watcher.snapshot()[0].to_dict(), head_only=head_only)
        elif route == "/file.pdf":
            watcher.poll()
            data, state = watcher.get_pdf()
            if data is None:
                self._json(HTTPStatus.NOT_FOUND, {"error": "PDF not ready yet"}, head_only=head_only)
                return
            disp = _SAFE_DISP_RE.sub("_", state.file) or "document.pdf"
            self._send(HTTPStatus.OK, data, "application/pdf", head_only=head_only, extra={"ETag": f'"v{state.version}"', "Content-Disposition": f'inline; filename="{disp}"'})
        elif route == "/events":
            self._handle_events(head_only=head_only)
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {route}"}, head_only=head_only)

    def _handle_events(self, *, head_only: bool) -> None:
        self.send_response(HTTPStatus.OK)
        for k, v in (
            ("Content-Type", "text/event-stream; charset=utf-8"), ("Cache-Control", "no-cache"),
            ("Connection", "close"), ("X-Accel-Buffering", "no"),
            ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"),
        ):
            self.send_header(k, v)
        self.end_headers()
        if head_only:
            return
        watcher = self.server.watcher
        watcher.poll()
        state, seq = watcher.snapshot()
        try:
            self.wfile.write(f"data: {json.dumps(state.to_dict(), ensure_ascii=False)}\n\n".encode("utf-8"))
            self.wfile.flush()
            while not watcher.stopped:
                state, seq, changed = watcher.wait_for_change(seq, timeout=15.0)
                if watcher.stopped:
                    break
                chunk = f"data: {json.dumps(state.to_dict(), ensure_ascii=False)}\n\n".encode("utf-8") if changed else b": heartbeat\n\n"
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return


def create_pdf_server(
    pdf_path: Path | str, *, host: str = "127.0.0.1", port: int = 0, poll_interval: float = 0.35
) -> PdfWatchServer:
    """Create a live-reloading ThreadingHTTPServer watching a single PDF file."""
    return PdfWatchServer((host, port), PdfWatcher(pdf_path, poll_interval=poll_interval))


def _try_rex_forward(port: int, *, explicit: bool) -> bool:
    """Attempt `rex forward open <port>`. Return True on exit 0."""
    rex_bin = shutil.which("rex")
    if not rex_bin:
        if explicit:
            print(f"Note: 'rex' not found on PATH; forward port {port} manually.", flush=True)
        return False
    try:
        res = subprocess.run([rex_bin, "forward", "open", str(port)], check=False, capture_output=True, text=True, timeout=10)
        if res.returncode == 0:
            return True
        detail = (res.stderr or res.stdout or "").strip()
        suffix = f" ({detail})" if detail else ""
        print(f"Note: rex forward open {port} exited {res.returncode}{suffix}", flush=True)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"Note: rex forward open {port} failed: {exc}", flush=True)
    return False


def serve_pdf(
    pdf_path: Path | str, *, host: str = "127.0.0.1", port: int = 8777, open_browser: bool = False, rex_forward: bool = False
) -> None:
    """Serve a live-updating PDF preview until interrupted."""
    server = create_pdf_server(pdf_path, host=host, port=port)
    bound_host, bound_port = server.server_address[:2]
    url = f"http://{bound_host}:{bound_port}/"
    print(f"Watching: {server.watcher.path}", flush=True)
    print(f"Local URL: {url}", flush=True)
    print(f"Remote:    rex forward open {bound_port}  (or ssh -L {bound_port}:localhost:{bound_port} <host>)", flush=True)
    in_rex = bool(os.environ.get("REX_SESSION_ID") or os.environ.get("REX_BLOCK_ID"))
    if rex_forward:
        _try_rex_forward(bound_port, explicit=True)
    elif open_browser:
        if not (in_rex and _try_rex_forward(bound_port, explicit=False)):
            try:
                webbrowser.open(url)
            except Exception:
                pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
