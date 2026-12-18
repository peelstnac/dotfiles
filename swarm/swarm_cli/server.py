"""Offline Antigravity-style live Swarm Board HTTP viewer (`swarm ui`).

Python 3.9-3.15 stdlib only. Serves a single self-contained HTML UI and
read-only JSON/log/artifact endpoints over local HTTP (SSH tunnel friendly),
with optional `--steer` POST support to append messages to `board.jsonl`.
"""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit
import webbrowser

from swarm_cli import board

UI_HTML_PATH = Path(__file__).resolve().parent / "ui" / "index.html"

_MAX_POST_BYTES = 1024 * 1024  # 1 MiB cap for steering payloads
_DEFAULT_LOG_TAIL = 200
_MAX_LOG_TAIL = 5000

_SAFE_LOG_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_SAFE_SENDER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")

_INDEX_CSP = (
    "default-src 'self' 'unsafe-inline' data: blob:; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "media-src 'self' blob:; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'self'"
)

_ARTIFACT_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"

_EXTRA_MIME_TYPES: dict[str, str] = {
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".avif": "image/avif",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".ogg": "video/ogg",
    ".json": "application/json; charset=utf-8",
    ".jsonl": "application/x-ndjson; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".tsv": "text/tab-separated-values; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".patch": "text/plain; charset=utf-8",
    ".diff": "text/plain; charset=utf-8",
    ".py": "text/plain; charset=utf-8",
    ".sh": "text/plain; charset=utf-8",
    ".yaml": "text/plain; charset=utf-8",
    ".yml": "text/plain; charset=utf-8",
    ".toml": "text/plain; charset=utf-8",
    ".xml": "text/plain; charset=utf-8",
    ".html": "text/plain; charset=utf-8",
    ".htm": "text/plain; charset=utf-8",
    ".pdf": "application/pdf",
}


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_run_active(meta: dict[str, Any]) -> bool:
    status = str(meta.get("status", ""))
    if status not in ("starting", "running"):
        return False
    rpid = meta.get("runner_pid")
    return True if status == "starting" and not rpid else _pid_alive(rpid)


def _is_unsafe_run_id(run_id: str) -> bool:
    return (
        not run_id
        or "\x00" in run_id
        or "/" in run_id
        or "\\" in run_id
        or ".." in run_id
        or run_id in {".", ".."}
        or run_id.startswith(".")
    )


def _read_text_confined(base_dir: Path, target: Path) -> str:
    try:
        base_resolved = base_dir.resolve()
        resolved = target.resolve()
    except OSError:
        return ""
    if not resolved.is_relative_to(base_resolved) or not resolved.is_file():
        return ""
    try:
        return resolved.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _parse_byte_range(header: str, total: int) -> tuple[int, int] | None:
    """Parse a single HTTP `Range: bytes=...` header. Returns (start, end) inclusive."""
    match = _RANGE_RE.match(header.strip())
    if not match or total <= 0:
        return None
    raw_start, raw_end = match.group(1), match.group(2)
    if not raw_start and not raw_end:
        return None
    if not raw_start:
        suffix = int(raw_end)
        if suffix <= 0:
            return None
        start = max(0, total - suffix)
        end = total - 1
    else:
        start = int(raw_start)
        end = int(raw_end) if raw_end else total - 1
        if start >= total:
            return None
        end = min(end, total - 1)
    if start > end:
        return None
    return start, end


def _guess_mime_type(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in _EXTRA_MIME_TYPES:
        return _EXTRA_MIME_TYPES[suffix]
    guessed, _ = mimetypes.guess_type(str(path))
    if guessed:
        if guessed.startswith("text/"):
            return f"{guessed}; charset=utf-8"
        return guessed
    return "application/octet-stream"


def _list_runs_summary(state_root: Path) -> list[dict[str, Any]]:
    if not state_root.is_dir():
        return []
    root_resolved = state_root.resolve()
    summaries: list[dict[str, Any]] = []
    try:
        entries = list(root_resolved.iterdir())
    except OSError:
        return []

    for child in entries:
        if _is_unsafe_run_id(child.name):
            continue
        try:
            child_resolved = child.resolve()
        except OSError:
            continue
        if not child_resolved.is_relative_to(root_resolved) or child_resolved == root_resolved:
            continue
        if not child_resolved.is_dir():
            continue
        meta_path = child_resolved / "meta.json"
        try:
            meta_resolved = meta_path.resolve()
        except OSError:
            continue
        if not meta_resolved.is_relative_to(child_resolved) or not meta_resolved.is_file():
            continue
        try:
            meta = board.load_meta(child_resolved)
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue

        agents_obj = meta.get("agents")
        agent_count = len(agents_obj) if isinstance(agents_obj, dict) else 0
        report_md = _read_text_confined(child_resolved, child_resolved / "report.md")
        posts = board.read_posts(child_resolved)

        default_backend = str(meta.get("default_backend", ""))
        default_model = str(meta.get("default_model", ""))
        worker_backend = str(meta.get("worker_backend") or default_backend)
        worker_model = (
            str(meta["worker_model"])
            if "worker_model" in meta and meta["worker_model"] is not None
            else default_model
        )

        summaries.append(
            {
                "id": child.name,
                "mode": str(meta.get("mode", "3-tier")),
                "status": str(meta.get("status", "unknown")),
                "active": _is_run_active(meta),
                "branch": str(meta.get("branch", "")),
                "snapshotted": bool(meta.get("snapshotted", False)),
                "default_backend": default_backend,
                "default_model": default_model,
                "worker_backend": worker_backend,
                "worker_model": worker_model,
                "total_turns": int(meta.get("total_turns", 0)),
                "max_turns": int(meta.get("max_turns", 100)),
                "post_count": len(posts),
                "agent_count": agent_count,
                "report_ready": bool(report_md.strip()),
                "created_at": str(meta.get("created_at", "")),
                "updated_at": str(meta.get("updated_at", "")),
            }
        )

    summaries.sort(
        key=lambda item: (1 if item["active"] else 0, item["created_at"], item["id"]),
        reverse=True,
    )
    return summaries


def _collect_cursors(run_dir: Path, meta: dict[str, Any]) -> dict[str, int]:
    cursors: dict[str, int] = {}
    cursors_dir = run_dir / "cursors"
    if cursors_dir.is_dir():
        try:
            cdir_resolved = cursors_dir.resolve()
            for child in cdir_resolved.iterdir():
                if child.name.startswith("."):
                    continue
                try:
                    resolved = child.resolve()
                except OSError:
                    continue
                if not resolved.is_relative_to(cdir_resolved) or not resolved.is_file():
                    continue
                try:
                    cursors[child.name] = int(resolved.read_text(encoding="utf-8").strip())
                except (OSError, ValueError):
                    continue
        except OSError:
            pass

    agents_obj = meta.get("agents")
    if isinstance(agents_obj, dict):
        for name in agents_obj:
            if name not in cursors:
                cursors[name] = board.get_cursor(run_dir, name)
    return cursors


def _list_artifacts(run_dir: Path) -> list[str]:
    artifacts_dir = run_dir / "artifacts"
    if not artifacts_dir.is_dir():
        return []
    try:
        base_resolved = artifacts_dir.resolve()
    except OSError:
        return []
    if not base_resolved.is_relative_to(run_dir.resolve()):
        return []

    found: list[str] = []
    for dirpath, _dirnames, filenames in os.walk(base_resolved, followlinks=False):
        dp = Path(dirpath)
        for fname in filenames:
            if fname.endswith(".tmp") and fname.startswith("."):
                continue
            full = dp / fname
            try:
                resolved = full.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(base_resolved) or not resolved.is_file():
                continue
            try:
                rel = full.relative_to(base_resolved).as_posix()
            except ValueError:
                continue
            found.append(rel)
    found.sort()
    return found


def _list_logs(run_dir: Path) -> list[str]:
    logs_dir = run_dir / "logs"
    if not logs_dir.is_dir():
        return []
    try:
        base_resolved = logs_dir.resolve()
    except OSError:
        return []
    if not base_resolved.is_relative_to(run_dir.resolve()):
        return []

    names: list[str] = []
    try:
        entries = list(base_resolved.iterdir())
    except OSError:
        return []

    for child in entries:
        if child.name.startswith(".") or not child.name.endswith(".log"):
            continue
        stem = child.name[:-4]
        if not _SAFE_LOG_NAME_RE.fullmatch(stem):
            continue
        try:
            resolved = child.resolve()
        except OSError:
            continue
        if not resolved.is_relative_to(base_resolved) or not resolved.is_file():
            continue
        names.append(stem)
    names.sort()
    return names


class SwarmHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer bound to a swarm state_root directory."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        state_root: Path,
        *,
        initial_run_id: str = "",
        allow_steer: bool = False,
        ui_html_path: Path = UI_HTML_PATH,
        quiet: bool = True,
    ) -> None:
        self.state_root = Path(state_root).resolve()
        self.initial_run_id = str(initial_run_id or "").strip()
        self.allow_steer = bool(allow_steer)
        self.ui_html_path = Path(ui_html_path).resolve()
        self.quiet = quiet
        super().__init__(server_address, SwarmRequestHandler)


class SwarmRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler for the offline live Swarm Board viewer."""

    server: SwarmHTTPServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if not getattr(self.server, "quiet", True):
            super().log_message(format, *args)

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        extra_headers: dict[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        if not head_only and body:
            self.wfile.write(body)

    def _send_json(
        self,
        status: int,
        payload: Any,
        *,
        extra_headers: dict[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self._send_bytes(
            status,
            body,
            "application/json; charset=utf-8",
            extra_headers=extra_headers,
            head_only=head_only,
        )

    def _send_error_json(
        self,
        status: int,
        message: str,
        *,
        extra_headers: dict[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        self._send_json(
            status,
            {"error": message},
            extra_headers=extra_headers,
            head_only=head_only,
        )

    def _method_not_allowed(self, allow: str = "GET, HEAD", message: str | None = None) -> None:
        msg = message or (
            "Method not allowed; swarm ui server is read-only (pass --steer to enable POST)"
            if not self.server.allow_steer
            else "Method not allowed"
        )
        self._send_error_json(
            HTTPStatus.METHOD_NOT_ALLOWED,
            msg,
            extra_headers={"Allow": allow},
        )

    def do_PUT(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_PATCH(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_DELETE(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch_read(head_only=True)

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch_read(head_only=False)

    def do_POST(self) -> None:  # noqa: N802
        if not self.server.allow_steer:
            self._method_not_allowed(
                allow="GET, HEAD",
                message="Method not allowed; swarm ui server is read-only (pass --steer to enable posting)",
            )
            return

        parsed = urlsplit(self.path)
        raw_path = parsed.path
        if raw_path.startswith("/api/runs/"):
            suffix = raw_path[len("/api/runs/") :]
            parts = suffix.split("/")
            if len(parts) == 2 and parts[1] == "post":
                self._handle_post_message(parts[0])
                return
            if len(parts) == 3 and parts[1] == "post" and parts[2] == "":
                self._handle_post_message(parts[0])
                return

        self._method_not_allowed(
            allow="GET, HEAD",
            message=f"POST is only supported on /api/runs/<id>/post (got {raw_path})",
        )

    def _dispatch_read(self, *, head_only: bool) -> None:
        parsed = urlsplit(self.path)
        raw_path = parsed.path
        qs = parse_qs(parsed.query, keep_blank_values=False)

        if raw_path in {"/", "/index.html"}:
            self._handle_index(head_only=head_only)
            return

        if raw_path in {"/api/runs", "/api/runs/"}:
            self._handle_runs_list(head_only=head_only)
            return

        if raw_path.startswith("/api/runs/"):
            self._handle_run_routes(raw_path, qs, head_only=head_only)
            return

        self._send_error_json(
            HTTPStatus.NOT_FOUND,
            f"Not found: {raw_path}",
            head_only=head_only,
        )

    def _handle_index(self, *, head_only: bool) -> None:
        ui_path = self.server.ui_html_path
        if not ui_path.is_file():
            self._send_error_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                f"UI asset missing: {ui_path.name}",
                head_only=head_only,
            )
            return
        body = ui_path.read_bytes()
        self._send_bytes(
            HTTPStatus.OK,
            body,
            "text/html; charset=utf-8",
            extra_headers={"Content-Security-Policy": _INDEX_CSP},
            head_only=head_only,
        )

    def _handle_runs_list(self, *, head_only: bool) -> None:
        runs = _list_runs_summary(self.server.state_root)
        initial_id = self.server.initial_run_id
        if not initial_id and runs:
            initial_id = runs[0]["id"]
        payload = {
            "state_root": str(self.server.state_root),
            "initial_run_id": initial_id,
            "allow_steer": self.server.allow_steer,
            "runs": runs,
        }
        self._send_json(HTTPStatus.OK, payload, head_only=head_only)

    def _resolve_run_or_error(
        self,
        raw_id: str,
        *,
        head_only: bool = False,
    ) -> tuple[str, Path, dict[str, Any]] | None:
        decoded_id = unquote(raw_id)
        if _is_unsafe_run_id(decoded_id):
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                f"Invalid run ID: {decoded_id}",
                head_only=head_only,
            )
            return None

        root_resolved = self.server.state_root
        try:
            run_dir = (root_resolved / decoded_id).resolve()
        except OSError:
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "Invalid run path",
                head_only=head_only,
            )
            return None

        if not run_dir.is_relative_to(root_resolved) or run_dir == root_resolved:
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "Run path escapes state root",
                head_only=head_only,
            )
            return None

        meta_path = run_dir / "meta.json"
        try:
            meta_resolved = meta_path.resolve()
        except OSError:
            self._send_error_json(
                HTTPStatus.NOT_FOUND,
                f"Run not found: {decoded_id}",
                head_only=head_only,
            )
            return None

        if not meta_resolved.is_relative_to(run_dir):
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "Run metadata escapes run directory",
                head_only=head_only,
            )
            return None

        if not meta_resolved.is_file():
            self._send_error_json(
                HTTPStatus.NOT_FOUND,
                f"Run not found: {decoded_id}",
                head_only=head_only,
            )
            return None

        try:
            meta = board.load_meta(run_dir)
        except (OSError, ValueError) as exc:
            self._send_error_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                f"Unable to load run metadata: {exc}",
                head_only=head_only,
            )
            return None

        if not isinstance(meta, dict):
            self._send_error_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "Corrupt run metadata",
                head_only=head_only,
            )
            return None

        return decoded_id, run_dir, meta

    def _handle_run_routes(
        self,
        raw_path: str,
        qs: dict[str, list[str]],
        *,
        head_only: bool,
    ) -> None:
        # Preserve raw segments before unquoting so encoded slashes/dots stay bounded.
        suffix = raw_path[len("/api/runs/") :]
        parts = suffix.split("/")
        if not parts or not parts[0]:
            self._send_error_json(
                HTTPStatus.NOT_FOUND,
                "Missing run ID",
                head_only=head_only,
            )
            return

        raw_id = parts[0]

        # /api/runs/<id>
        if len(parts) == 1 or (len(parts) == 2 and parts[1] == ""):
            resolved = self._resolve_run_or_error(raw_id, head_only=head_only)
            if resolved is None:
                return
            run_id, run_dir, meta = resolved
            self._handle_run_detail(run_id, run_dir, meta, head_only=head_only)
            return

        subroute = parts[1]

        # /api/runs/<id>/board
        if subroute == "board" and (len(parts) == 2 or (len(parts) == 3 and parts[2] == "")):
            resolved = self._resolve_run_or_error(raw_id, head_only=head_only)
            if resolved is None:
                return
            _, run_dir, meta = resolved
            self._handle_run_board(run_dir, meta, qs, head_only=head_only)
            return

        # /api/runs/<id>/logs/<agent>
        if subroute == "logs":
            resolved = self._resolve_run_or_error(raw_id, head_only=head_only)
            if resolved is None:
                return
            _, run_dir, _ = resolved
            if len(parts) < 3 or (len(parts) == 3 and not parts[2]):
                self._send_error_json(
                    HTTPStatus.NOT_FOUND,
                    "Missing log agent name",
                    head_only=head_only,
                )
                return
            if len(parts) > 3:
                self._send_error_json(
                    HTTPStatus.FORBIDDEN,
                    "Path traversal denied in log path",
                    head_only=head_only,
                )
                return
            self._handle_run_log(run_dir, parts[2], qs, head_only=head_only)
            return

        # /api/runs/<id>/artifact/<relpath>
        if subroute == "artifact":
            resolved = self._resolve_run_or_error(raw_id, head_only=head_only)
            if resolved is None:
                return
            _, run_dir, _ = resolved
            if len(parts) < 3:
                self._send_error_json(
                    HTTPStatus.NOT_FOUND,
                    "Missing artifact path",
                    head_only=head_only,
                )
                return
            raw_rel = "/".join(parts[2:])
            self._handle_artifact(run_dir, raw_rel, head_only=head_only)
            return

        # /api/runs/<id>/post is POST-only
        if subroute == "post" and (len(parts) == 2 or (len(parts) == 3 and parts[2] == "")):
            allow = "POST" if self.server.allow_steer else ""
            self._send_error_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                "Use POST to append a board message (requires --steer)",
                extra_headers={"Allow": allow} if allow else None,
                head_only=head_only,
            )
            return

        self._send_error_json(
            HTTPStatus.NOT_FOUND,
            f"Not found: {raw_path}",
            head_only=head_only,
        )

    def _handle_run_detail(
        self,
        run_id: str,
        run_dir: Path,
        meta: dict[str, Any],
        *,
        head_only: bool,
    ) -> None:
        cursors = _collect_cursors(run_dir, meta)
        agents_raw = meta.get("agents")
        agents_copy: dict[str, Any] = {}
        if isinstance(agents_raw, dict):
            for name, ag in agents_raw.items():
                if isinstance(ag, dict):
                    entry = dict(ag)
                    entry["pid_alive"] = _pid_alive(ag.get("pid"))
                    entry["cursor"] = int(cursors.get(name, 0))
                    agents_copy[name] = entry

        meta_copy = dict(meta)
        meta_copy["agents"] = agents_copy

        brief_md = _read_text_confined(run_dir, run_dir / "brief.md")
        report_md = _read_text_confined(run_dir, run_dir / "report.md")
        posts = board.read_posts(run_dir)

        payload = {
            "id": run_id,
            "meta": meta_copy,
            "active": _is_run_active(meta),
            "runner_alive": _pid_alive(meta.get("runner_pid")),
            "cursors": cursors,
            "brief_md": brief_md,
            "report_md": report_md,
            "report_ready": bool(report_md.strip()),
            "artifacts": _list_artifacts(run_dir),
            "logs": _list_logs(run_dir),
            "post_count": len(posts),
        }
        self._send_json(HTTPStatus.OK, payload, head_only=head_only)

    def _handle_run_board(
        self,
        run_dir: Path,
        meta: dict[str, Any],
        qs: dict[str, list[str]],
        *,
        head_only: bool,
    ) -> None:
        since = 0
        raw_since_list = qs.get("since")
        if raw_since_list:
            try:
                since = int(raw_since_list[0].strip())
            except ValueError:
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    f"Invalid since parameter: {raw_since_list[0]}",
                    head_only=head_only,
                )
                return
            if since < 0:
                since = 0

        all_posts = board.read_posts(run_dir)
        head = max((int(p["seq"]) for p in all_posts), default=0)
        posts = [p for p in all_posts if int(p["seq"]) > since]
        payload = {
            "posts": posts,
            "head": head,
            "active": _is_run_active(meta),
            "status": str(meta.get("status", "unknown")),
        }
        self._send_json(HTTPStatus.OK, payload, head_only=head_only)

    def _handle_run_log(
        self,
        run_dir: Path,
        raw_agent: str,
        qs: dict[str, list[str]],
        *,
        head_only: bool,
    ) -> None:
        agent = unquote(raw_agent)
        if not _SAFE_LOG_NAME_RE.fullmatch(agent):
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "Forbidden log agent name",
                head_only=head_only,
            )
            return

        tail = _DEFAULT_LOG_TAIL
        raw_tail_list = qs.get("tail")
        if raw_tail_list:
            try:
                tail = int(raw_tail_list[0].strip())
            except ValueError:
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    f"Invalid tail parameter: {raw_tail_list[0]}",
                    head_only=head_only,
                )
                return
            if tail < 1:
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    "tail must be >= 1",
                    head_only=head_only,
                )
                return
            if tail > _MAX_LOG_TAIL:
                tail = _MAX_LOG_TAIL

        logs_dir = (run_dir / "logs").resolve()
        candidate = (logs_dir / f"{agent}.log").resolve()
        if not candidate.is_relative_to(logs_dir) or candidate == logs_dir:
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "Path traversal denied",
                head_only=head_only,
            )
            return

        if not candidate.is_file():
            self._send_error_json(
                HTTPStatus.NOT_FOUND,
                f"Log not found: {agent}",
                head_only=head_only,
            )
            return

        try:
            content = candidate.read_text(encoding="utf-8", errors="replace")
        except OSError:
            self._send_error_json(
                HTTPStatus.NOT_FOUND,
                f"Unable to read log: {agent}",
                head_only=head_only,
            )
            return

        lines = content.splitlines()
        total_lines = len(lines)
        truncated = total_lines > tail
        selected = lines[-tail:] if truncated else lines
        payload = {
            "agent": agent,
            "text": "\n".join(selected),
            "total_lines": total_lines,
            "truncated": truncated,
        }
        self._send_json(HTTPStatus.OK, payload, head_only=head_only)

    def _handle_artifact(
        self,
        run_dir: Path,
        raw_rel: str,
        *,
        head_only: bool,
    ) -> None:
        relpath = unquote(raw_rel)
        if (
            not relpath
            or "\x00" in relpath
            or "\\" in relpath
            or relpath.startswith("/")
        ):
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "Forbidden artifact path",
                head_only=head_only,
            )
            return

        rel_obj = Path(relpath)
        if rel_obj.is_absolute() or ".." in rel_obj.parts:
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "Path traversal denied",
                head_only=head_only,
            )
            return

        artifacts_dir = (run_dir / "artifacts").resolve()
        candidate = (artifacts_dir / rel_obj).resolve()
        if not candidate.is_relative_to(artifacts_dir) or candidate == artifacts_dir:
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "Path traversal denied",
                head_only=head_only,
            )
            return

        if not candidate.is_file():
            self._send_error_json(
                HTTPStatus.NOT_FOUND,
                f"Artifact not found: {relpath}",
                head_only=head_only,
            )
            return

        try:
            data = candidate.read_bytes()
        except OSError:
            self._send_error_json(
                HTTPStatus.NOT_FOUND,
                f"Unable to read artifact: {relpath}",
                head_only=head_only,
            )
            return

        content_type = _guess_mime_type(candidate)
        base_headers = {
            "Accept-Ranges": "bytes",
            "Content-Security-Policy": _ARTIFACT_CSP,
        }
        range_header = self.headers.get("Range")
        if range_header:
            parsed_range = _parse_byte_range(range_header, len(data))
            if parsed_range is None:
                headers_416 = dict(base_headers)
                headers_416["Content-Range"] = f"bytes */{len(data)}"
                self._send_bytes(
                    HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
                    b"",
                    content_type,
                    extra_headers=headers_416,
                    head_only=head_only,
                )
                return
            start, end = parsed_range
            chunk = data[start : end + 1]
            headers_206 = dict(base_headers)
            headers_206["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
            self._send_bytes(
                HTTPStatus.PARTIAL_CONTENT,
                chunk,
                content_type,
                extra_headers=headers_206,
                head_only=head_only,
            )
            return

        self._send_bytes(
            HTTPStatus.OK,
            data,
            content_type,
            extra_headers=base_headers,
            head_only=head_only,
        )

    def _handle_post_message(self, raw_id: str) -> None:
        resolved = self._resolve_run_or_error(raw_id)
        if resolved is None:
            return
        _, run_dir, meta = resolved

        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "Missing Content-Length header")
            return
        try:
            content_len = int(raw_len.strip())
        except ValueError:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "Invalid Content-Length header")
            return
        if content_len <= 0:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "Empty request body")
            return
        if content_len > _MAX_POST_BYTES:
            self._send_error_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Payload exceeds 1 MiB limit")
            return

        raw_body = self.rfile.read(content_len)
        try:
            data = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "Request body must be valid UTF-8 JSON")
            return

        if not isinstance(data, dict):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "JSON payload must be an object")
            return

        body_val = data.get("body")
        if not isinstance(body_val, str) or not body_val.strip():
            self._send_error_json(HTTPStatus.BAD_REQUEST, "Field 'body' must be a non-empty string")
            return

        sender_raw = data.get("sender")
        if sender_raw is None or (isinstance(sender_raw, str) and not sender_raw.strip()):
            sender = "coordinator" if meta.get("mode") == "2-tier" else "user"
        elif isinstance(sender_raw, str):
            sender = sender_raw.strip()
            if not _SAFE_SENDER_RE.fullmatch(sender):
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    "Field 'sender' must match [A-Za-z0-9][A-Za-z0-9_-]{0,31}",
                )
                return
        else:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "Field 'sender' must be a string")
            return

        try:
            entry = board.post_message(run_dir, sender, body_val.strip())
        except (OSError, TimeoutError) as exc:
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, f"Failed to append post: {exc}")
            return

        self._send_json(HTTPStatus.CREATED, {"entry": entry})


def create_server(
    state_root: Path | str,
    *,
    initial_run_id: str = "",
    host: str = "127.0.0.1",
    port: int = 0,
    allow_steer: bool = False,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer serving the offline Swarm Board viewer."""
    return SwarmHTTPServer(
        (host, port),
        state_root=Path(state_root),
        initial_run_id=initial_run_id,
        allow_steer=allow_steer,
    )


def serve_ui(
    state_root: Path | str,
    *,
    initial_run_id: str = "",
    host: str = "127.0.0.1",
    port: int = 8766,
    open_browser: bool = False,
    allow_steer: bool = False,
) -> None:
    """Start the local Swarm Board UI server until interrupted."""
    resolved_root = Path(state_root).resolve()
    server = create_server(
        resolved_root,
        initial_run_id=initial_run_id,
        host=host,
        port=port,
        allow_steer=allow_steer,
    )
    bound_host, bound_port = server.server_address[:2]
    url = f"http://{bound_host}:{bound_port}"
    mode_label = "steer enabled" if allow_steer else "read-only"
    print(f"swarm ui serving {resolved_root} at {url} ({mode_label})", flush=True)
    if open_browser:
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
