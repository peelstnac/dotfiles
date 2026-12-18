"""Fixed offline read-only HTTP viewer server (`lab ui`).

Python 3.9-3.15 stdlib only. Serves a single self-contained HTML UI and
read-only JSON/artifact endpoints over local HTTP (SSH tunnel friendly).
"""

from __future__ import annotations

import csv
import json
import mimetypes
import re
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from research.query import format_table, query_table
from research.store import (
    list_experiments,
    list_git_worktrees,
    load_env_config,
    load_experiment,
    normalize_exp_id,
    resolve_root,
)

UI_HTML_PATH = Path(__file__).resolve().parent / "ui" / "index.html"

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
    ".pdf": "application/pdf",
}


def _read_text_optional(path: Path) -> str:
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def _read_jsonl(path: Path) -> list[Any]:
    if not path.is_file():
        return []
    rows: list[Any] = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                rows.append(json.loads(stripped))
            except json.JSONDecodeError:
                continue
    return rows


def _read_csv_table(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"headers": [], "rows": []}
    with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.reader(fh)
        all_rows = list(reader)
    if not all_rows:
        return {"headers": [], "rows": []}
    return {"headers": all_rows[0], "rows": all_rows[1:]}


def _read_json_optional(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (json.JSONDecodeError, OSError):
        return None


def _parse_bool(raw: str | None) -> bool:
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _parse_byte_range(header: str, total: int) -> tuple[int, int] | None:
    """Parse a single HTTP `Range: bytes=...` header. Returns (start, end) inclusive."""
    match = _RANGE_RE.match(header.strip())
    if not match or total <= 0:
        return None
    raw_start, raw_end = match.group(1), match.group(2)
    if not raw_start and not raw_end:
        return None
    if not raw_start:
        # Suffix byte range: bytes=-N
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


def _safe_worktrees(root: Path) -> list[dict[str, Any]]:
    """Best-effort worktree listing for the repo owning `root`."""
    candidates: list[Path] = []
    try:
        cwd = Path.cwd()
        if resolve_root(cwd).resolve() == root.resolve():
            candidates.append(cwd)
    except Exception:
        pass

    if root.parent.name == ".git":
        candidates.append(root.parent.parent)
    elif root.name == ".research":
        candidates.append(root.parent)
    candidates.append(root)

    seen: set[Path] = set()
    for cand in candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.exists():
            continue
        seen.add(resolved)
        try:
            worktrees = list_git_worktrees(resolved)
            if worktrees:
                return worktrees
        except Exception:
            continue
    return []


def _is_unsafe_segment(segment: str) -> bool:
    return (
        not segment
        or "\x00" in segment
        or "/" in segment
        or "\\" in segment
        or segment in {".", ".."}
    )


class LabHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer bound to a specific lab research root."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        root: Path,
        ui_html_path: Path = UI_HTML_PATH,
        quiet: bool = True,
    ) -> None:
        self.lab_root = Path(root).resolve()
        self.ui_html_path = Path(ui_html_path).resolve()
        self.quiet = quiet
        super().__init__(server_address, LabRequestHandler)


class LabRequestHandler(BaseHTTPRequestHandler):
    """Strict read-only HTTP request handler for the `lab ui` viewer."""

    server: LabHTTPServer  # type: ignore[assignment]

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
        extra_headers: dict[str, str] | None = None,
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
        self.wfile.write(body)

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _send_error_json(self, status: int, message: str) -> None:
        self._send_json(status, {"error": message})

    def _method_not_allowed(self) -> None:
        body = json.dumps(
            {"error": "Method not allowed; lab ui server is strictly read-only"}
        ).encode("utf-8")
        self._send_bytes(
            HTTPStatus.METHOD_NOT_ALLOWED,
            body,
            "application/json; charset=utf-8",
            extra_headers={"Allow": "GET"},
        )

    def do_POST(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_PUT(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_PATCH(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_DELETE(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_HEAD(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        raw_path = parsed.path
        qs = parse_qs(parsed.query, keep_blank_values=False)

        if raw_path in {"/", "/index.html"}:
            self._handle_index()
            return

        if raw_path == "/api/overview":
            self._handle_overview()
            return

        if raw_path == "/api/experiments":
            self._handle_experiments_list()
            return

        if raw_path == "/api/table":
            self._handle_table(qs)
            return

        if raw_path.startswith("/api/experiments/"):
            self._handle_experiment_routes(raw_path)
            return

        self._send_error_json(HTTPStatus.NOT_FOUND, f"Not found: {raw_path}")

    def _handle_index(self) -> None:
        ui_path = self.server.ui_html_path
        if not ui_path.is_file():
            self._send_error_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                f"UI asset missing: {ui_path.name}",
            )
            return
        body = ui_path.read_bytes()
        csp = (
            "default-src 'self'; "
            "script-src 'unsafe-inline'; "
            "style-src 'unsafe-inline'; "
            "img-src 'self' data: blob:; "
            "media-src 'self' blob:; "
            "connect-src 'self'; "
            "font-src 'self'; "
            "object-src 'none'; "
            "base-uri 'self'"
        )
        self._send_bytes(
            HTTPStatus.OK,
            body,
            "text/html; charset=utf-8",
            extra_headers={"Content-Security-Policy": csp},
        )

    def _handle_overview(self) -> None:
        root = self.server.lab_root
        env_path, env = load_env_config()
        experiments = list_experiments(root)

        counts_by_status: dict[str, int] = {}
        threads_set: set[str] = set()
        for exp in experiments:
            status = str(exp.get("status") or "unknown")
            counts_by_status[status] = counts_by_status.get(status, 0) + 1
            thread = str(exp.get("thread") or "").strip()
            if thread:
                threads_set.add(thread)

        payload = {
            "root": str(root),
            "env_path": str(env_path),
            "env": env,
            "charter_md": _read_text_optional(root / "charter.md"),
            "decisions_md": _read_text_optional(root / "decisions.md"),
            "worktrees": _safe_worktrees(root),
            "counts_by_status": counts_by_status,
            "threads": sorted(threads_set),
        }
        self._send_json(HTTPStatus.OK, payload)

    def _handle_experiments_list(self) -> None:
        experiments = list_experiments(self.server.lab_root)
        self._send_json(HTTPStatus.OK, {"experiments": experiments})

    def _load_exp_or_404(self, raw_id: str) -> tuple[dict[str, Any], Path] | None:
        decoded_id = unquote(raw_id)
        if _is_unsafe_segment(decoded_id):
            self._send_error_json(HTTPStatus.NOT_FOUND, f"Invalid experiment ID: {decoded_id}")
            return None
        exp_id = normalize_exp_id(decoded_id)
        try:
            exp = load_experiment(self.server.lab_root, exp_id)
        except FileNotFoundError:
            self._send_error_json(HTTPStatus.NOT_FOUND, f"Experiment not found: {exp_id}")
            return None

        exp_dir = Path(exp["dir"]).resolve()
        experiments_root = (self.server.lab_root / "experiments").resolve()
        if not exp_dir.is_relative_to(experiments_root):
            self._send_error_json(HTTPStatus.FORBIDDEN, "Experiment path outside root")
            return None
        return exp, exp_dir

    def _handle_experiment_routes(self, raw_path: str) -> None:
        # Preserve raw segments before unquoting so encoded slashes/dots cannot
        # confuse route matching.
        suffix = raw_path[len("/api/experiments/"):]
        parts = suffix.split("/")
        if not parts or not parts[0]:
            self._send_error_json(HTTPStatus.NOT_FOUND, "Missing experiment ID")
            return

        raw_id = parts[0]

        # /api/experiments/<id> (optional trailing slash)
        if len(parts) == 1 or (len(parts) == 2 and parts[1] == ""):
            loaded = self._load_exp_or_404(raw_id)
            if loaded is None:
                return
            exp, exp_dir = loaded
            detail = dict(exp)
            detail["notes_md"] = _read_text_optional(exp_dir / "notes.md")
            detail["git_patch"] = _read_text_optional(exp_dir / "git.patch")
            detail["grid_manifest"] = _read_json_optional(
                exp_dir / "artifacts" / "grid.json"
            )
            self._send_json(HTTPStatus.OK, detail)
            return

        subroute = parts[1]

        if len(parts) == 2 and subroute == "curves":
            loaded = self._load_exp_or_404(raw_id)
            if loaded is None:
                return
            _, exp_dir = loaded
            self._send_json(HTTPStatus.OK, {"rows": _read_jsonl(exp_dir / "curves.jsonl")})
            return

        if len(parts) == 2 and subroute == "samples":
            loaded = self._load_exp_or_404(raw_id)
            if loaded is None:
                return
            _, exp_dir = loaded
            self._send_json(HTTPStatus.OK, {"rows": _read_jsonl(exp_dir / "samples.jsonl")})
            return

        if len(parts) == 2 and subroute == "table":
            loaded = self._load_exp_or_404(raw_id)
            if loaded is None:
                return
            _, exp_dir = loaded
            self._send_json(HTTPStatus.OK, _read_csv_table(exp_dir / "table.csv"))
            return

        if subroute == "artifact" and len(parts) >= 3:
            loaded = self._load_exp_or_404(raw_id)
            if loaded is None:
                return
            _, exp_dir = loaded
            raw_rel = "/".join(parts[2:])
            self._handle_artifact(exp_dir, raw_rel)
            return

        self._send_error_json(HTTPStatus.NOT_FOUND, f"Not found: {raw_path}")

    def _handle_artifact(self, exp_dir: Path, raw_rel: str) -> None:
        relpath = unquote(raw_rel)
        if not relpath or "\x00" in relpath or "\\" in relpath or relpath.startswith("/"):
            self._send_error_json(HTTPStatus.FORBIDDEN, "Forbidden artifact path")
            return

        rel_obj = Path(relpath)
        if rel_obj.is_absolute() or ".." in rel_obj.parts:
            self._send_error_json(HTTPStatus.FORBIDDEN, "Path traversal denied")
            return

        artifacts_dir = (exp_dir / "artifacts").resolve()
        candidate = (artifacts_dir / rel_obj).resolve()

        if not candidate.is_relative_to(artifacts_dir) or candidate == artifacts_dir:
            self._send_error_json(HTTPStatus.FORBIDDEN, "Path traversal denied")
            return

        if not candidate.is_file():
            self._send_error_json(HTTPStatus.NOT_FOUND, f"Artifact not found: {relpath}")
            return

        try:
            data = candidate.read_bytes()
        except OSError:
            self._send_error_json(HTTPStatus.NOT_FOUND, f"Unable to read artifact: {relpath}")
            return

        content_type = _guess_mime_type(candidate)
        range_header = self.headers.get("Range")
        if range_header:
            parsed_range = _parse_byte_range(range_header, len(data))
            if parsed_range is None:
                self._send_bytes(
                    HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
                    b"",
                    content_type,
                    extra_headers={
                        "Accept-Ranges": "bytes",
                        "Content-Range": f"bytes */{len(data)}",
                    },
                )
                return
            start, end = parsed_range
            chunk = data[start : end + 1]
            self._send_bytes(
                HTTPStatus.PARTIAL_CONTENT,
                chunk,
                content_type,
                extra_headers={
                    "Accept-Ranges": "bytes",
                    "Content-Range": f"bytes {start}-{end}/{len(data)}",
                },
            )
            return

        self._send_bytes(
            HTTPStatus.OK,
            data,
            content_type,
            extra_headers={"Accept-Ranges": "bytes"},
        )

    def _handle_table(self, qs: dict[str, list[str]]) -> None:
        def _one(key: str) -> str | None:
            vals = qs.get(key)
            if not vals:
                return None
            val = vals[0].strip()
            return val if val else None

        status_vals = [v.strip() for v in qs.get("status", []) if v.strip()]
        status_arg = ",".join(status_vals) if status_vals else None

        where_vals = [v.strip() for v in qs.get("where", []) if v.strip()]
        where_arg = where_vals if where_vals else None

        limit_arg: int | None = None
        raw_limit = _one("limit")
        if raw_limit is not None:
            try:
                limit_arg = int(raw_limit)
            except ValueError:
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST, f"Invalid limit: {raw_limit}"
                )
                return

        include_invalidated = _parse_bool(_one("include_invalidated"))

        try:
            result = query_table(
                self.server.lab_root,
                thread=_one("thread"),
                status=status_arg,
                tier=_one("tier"),
                where=where_arg,
                include_invalidated=include_invalidated,
                rows=_one("rows"),
                cols=_one("cols"),
                val=_one("val"),
                delta_vs=_one("delta_vs"),
                sort=_one("sort"),
                limit=limit_arg,
            )
            payload = {
                "headers": result.get("headers", []),
                "rows": result.get("rows", []),
                "warnings": result.get("warnings", []),
                "meta": result.get("meta", {}),
                "markdown": format_table(result, "md"),
                "latex": format_table(result, "latex"),
                "csv": format_table(result, "csv"),
            }
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            return

        self._send_json(HTTPStatus.OK, payload)


def create_server(
    root: Path | str,
    host: str = "127.0.0.1",
    port: int = 0,
) -> ThreadingHTTPServer:
    """Create a read-only ThreadingHTTPServer serving the lab viewer."""
    return LabHTTPServer((host, port), root=Path(root))


def serve_ui(
    root: Path | str,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = False,
) -> None:
    """Start the local read-only lab UI server until interrupted."""
    resolved_root = Path(root).resolve()
    server = create_server(resolved_root, host=host, port=port)
    bound_host, bound_port = server.server_address[:2]
    url = f"http://{bound_host}:{bound_port}"
    print(f"lab ui serving {resolved_root} at {url}", flush=True)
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
