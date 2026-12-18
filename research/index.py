"""Disposable local SQLite index for fast SQL queries over research experiments.

The cache is stored outside $HOME and NFS (under ``${RESEARCH_CACHE_DIR}`` or
``/tmp/research-cache-<uid>``) and rebuilt atomically whenever the
``experiments/*/*.json`` fingerprint changes.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from research.store import flatten_dict, list_experiments

SCHEMA_VERSION = "2"

CORE_EXPERIMENT_COLUMNS: tuple[tuple[str, str], ...] = (
    ("id", "TEXT PRIMARY KEY"),
    ("title", "TEXT"),
    ("thread", "TEXT"),
    ("parent", "TEXT"),
    ("status", "TEXT"),
    ("tier", "TEXT"),
    ("created_at", "TEXT"),
    ("updated_at", "TEXT"),
    ("decision_rule", "TEXT"),
    ("cost", "TEXT"),
    ("worktree", "TEXT"),
    ("branch", "TEXT"),
    ("git_sha", "TEXT"),
    ("git_dirty", "INTEGER"),
    ("command", "TEXT"),
    ("host", "TEXT"),
    ("job_id", "TEXT"),
    ("telemetry_url", "TEXT"),
    ("output_dir", "TEXT"),
    ("verdict", "TEXT"),
    ("takeaway", "TEXT"),
    ("invalidated_reason", "TEXT"),
    ("superseded_by", "TEXT"),
    ("legacy_source", "TEXT"),
)

CORE_COLUMN_NAMES: frozenset[str] = frozenset(name.lower() for name, _ in CORE_EXPERIMENT_COLUMNS)

_KIND_PREFIX: dict[str, str] = {
    "param": "p_",
    "metric": "m_",
    "live": "l_",
}

_KIND_ORDER: tuple[str, ...] = ("param", "metric", "live")
_IDENT_RE = re.compile(r"[^A-Za-z0-9_]")


def _is_numeric(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return math.isfinite(float(value))
    return False


def _to_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True, ensure_ascii=False)
    return str(value)


def _quote_ident(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _sanitize_key(key: str) -> str:
    cleaned = _IDENT_RE.sub("_", key.strip())
    if not cleaned:
        return "field"
    return cleaned


def _extract_core_values(exp: dict[str, Any]) -> dict[str, Any]:
    """Extract normalized core column values, supporting flat or nested git info."""
    git_info = exp.get("git") if isinstance(exp.get("git"), dict) else {}

    worktree = exp.get("worktree")
    if not worktree and isinstance(git_info, dict):
        worktree = git_info.get("worktree") or git_info.get("toplevel") or ""

    branch = exp.get("branch")
    if not branch and isinstance(git_info, dict):
        branch = git_info.get("branch") or ""

    git_sha = exp.get("git_sha")
    if not git_sha and isinstance(git_info, dict):
        git_sha = git_info.get("sha") or git_info.get("git_sha") or ""

    raw_dirty = exp.get("git_dirty")
    if raw_dirty is None and isinstance(git_info, dict):
        raw_dirty = git_info.get("dirty")
    git_dirty = None if raw_dirty is None else (1 if bool(raw_dirty) else 0)

    return {
        "id": str(exp.get("id") or ""),
        "title": str(exp.get("title") or ""),
        "thread": str(exp.get("thread") or ""),
        "parent": str(exp.get("parent") or ""),
        "status": str(exp.get("status") or ""),
        "tier": str(exp.get("tier") or ""),
        "created_at": str(exp.get("created_at") or ""),
        "updated_at": str(exp.get("updated_at") or ""),
        "decision_rule": str(exp.get("decision_rule") or ""),
        "cost": str(exp.get("cost") or ""),
        "worktree": str(worktree or ""),
        "branch": str(branch or ""),
        "git_sha": str(git_sha or ""),
        "git_dirty": git_dirty,
        "command": str(exp.get("command") or ""),
        "host": str(exp.get("host") or ""),
        "job_id": str(exp.get("job_id") or ""),
        "telemetry_url": str(exp.get("telemetry_url") or ""),
        "output_dir": str(exp.get("output_dir") or ""),
        "verdict": str(exp.get("verdict") or ""),
        "takeaway": str(exp.get("takeaway") or ""),
        "invalidated_reason": str(exp.get("invalidated_reason") or ""),
        "superseded_by": str(exp.get("superseded_by") or ""),
        "legacy_source": str(exp.get("legacy_source") or ""),
    }


def cache_db_path(root: Path) -> Path:
    """Return the local non-NFS SQLite cache path for ``root``.

    Uses ``${RESEARCH_CACHE_DIR:-/tmp/research-cache-<uid>}/<sha256[:16]>.sqlite``
    and ensures the parent cache directory exists with ``0700`` permissions.
    """
    resolved_root = Path(root).resolve()
    env_cache = os.environ.get("RESEARCH_CACHE_DIR", "").strip()
    if env_cache:
        cache_dir = Path(env_cache).expanduser()
    else:
        uid = os.getuid() if hasattr(os, "getuid") else 0
        cache_dir = Path(f"/tmp/research-cache-{uid}")

    cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Enforce 0700 unless the user explicitly pointed at a shared system temp dir.
    try:
        sys_tmp = Path(tempfile.gettempdir()).resolve()
        if cache_dir.resolve() != sys_tmp:
            os.chmod(cache_dir, 0o700)
    except OSError:
        pass

    digest = hashlib.sha256(str(resolved_root).encode("utf-8")).hexdigest()[:16]
    return cache_dir / f"{digest}.sqlite"


def _compute_fingerprint(root: Path) -> str:
    """Compute a fast fingerprint across ``experiments/*/*.json``."""
    exps_dir = Path(root) / "experiments"
    if not exps_dir.is_dir():
        return f"v{SCHEMA_VERSION}:0:0:0"

    file_count = 0
    max_mtime_ns = 0
    sum_mtime_ns = 0
    total_size = 0
    try:
        with os.scandir(exps_dir) as top_entries:
            for exp_entry in top_entries:
                if not exp_entry.is_dir():
                    continue
                try:
                    with os.scandir(exp_entry.path) as sub_entries:
                        for sub in sub_entries:
                            if not sub.name.endswith(".json") or not sub.is_file():
                                continue
                            try:
                                st = sub.stat()
                            except OSError:
                                continue
                            file_count += 1
                            if st.st_mtime_ns > max_mtime_ns:
                                max_mtime_ns = st.st_mtime_ns
                            sum_mtime_ns += st.st_mtime_ns
                            total_size += st.st_size
                except OSError:
                    continue
    except OSError:
        return f"v{SCHEMA_VERSION}:0:0:0:0"

    return f"v{SCHEMA_VERSION}:{file_count}:{max_mtime_ns}:{sum_mtime_ns}:{total_size}"


def _read_cached_fingerprint(db_path: Path) -> str | None:
    if not db_path.is_file():
        return None
    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            row = conn.execute(
                "SELECT value FROM _meta WHERE key = 'fingerprint'"
            ).fetchone()
            return str(row[0]) if row else None
    except sqlite3.Error:
        return None


def _resolve_dynamic_columns(
    exp_flats: list[tuple[dict[str, Any], dict[str, dict[str, Any]]]]
) -> list[tuple[str, str, str, str]]:
    """Assign sanitized SQL column names and SQLite types for dynamic keys.

    Returns a list of ``(kind, original_key, sql_col_name, sql_type)`` tuples.
    """
    observed_values: dict[tuple[str, str], list[Any]] = {}
    for _, kind_maps in exp_flats:
        for kind in _KIND_ORDER:
            flat = kind_maps[kind]
            for key, val in flat.items():
                observed_values.setdefault((kind, key), []).append(val)

    used_lower: set[str] = set(CORE_COLUMN_NAMES)
    columns: list[tuple[str, str, str, str]] = []

    for kind in _KIND_ORDER:
        keys = sorted(k for k_kind, k in observed_values if k_kind == kind)
        prefix = _KIND_PREFIX[kind]
        for key in keys:
            sanitized = _sanitize_key(key)
            needs_prefix = (
                sanitized[0].isdigit()
                or sanitized.lower() in used_lower
            )
            candidate = f"{prefix}{sanitized}" if needs_prefix else sanitized
            if candidate.lower() in used_lower:
                base = f"{prefix}{sanitized}"
                candidate = base
                idx = 2
                while candidate.lower() in used_lower:
                    candidate = f"{base}_{idx}"
                    idx += 1

            used_lower.add(candidate.lower())

            vals = [v for v in observed_values[(kind, key)] if v is not None]
            if vals and all(_is_numeric(v) for v in vals):
                sql_type = "REAL"
            else:
                sql_type = "TEXT"

            columns.append((kind, key, candidate, sql_type))

    return columns


def _build_index_db(root: Path, db_path: Path, fingerprint: str) -> None:
    experiments = list_experiments(root)
    exp_flats: list[tuple[dict[str, Any], dict[str, dict[str, Any]]]] = []
    for exp in experiments:
        params = exp.get("params") if isinstance(exp.get("params"), dict) else {}
        metrics = exp.get("metrics") if isinstance(exp.get("metrics"), dict) else {}
        live = exp.get("live") if isinstance(exp.get("live"), dict) else {}
        kind_maps = {
            "param": flatten_dict(params),
            "metric": flatten_dict(metrics),
            "live": flatten_dict(live),
        }
        exp_flats.append((exp, kind_maps))

    dynamic_cols = _resolve_dynamic_columns(exp_flats)

    fd, tmp_name = tempfile.mkstemp(
        dir=str(db_path.parent),
        prefix=f".{db_path.stem}.",
        suffix=".sqlite.tmp",
    )
    os.close(fd)
    tmp_path = Path(tmp_name)

    try:
        with closing(sqlite3.connect(str(tmp_path))) as conn:
            conn.execute("PRAGMA journal_mode = DELETE")
            conn.execute("PRAGMA synchronous = OFF")

            conn.execute(
                "CREATE TABLE _meta (key TEXT PRIMARY KEY, value TEXT)"
            )

            exp_col_defs = [f"{_quote_ident(c)} {t}" for c, t in CORE_EXPERIMENT_COLUMNS]
            exp_col_defs.extend(
                [
                    '"params_json" TEXT',
                    '"metrics_json" TEXT',
                    '"live_json" TEXT',
                ]
            )
            conn.execute(f"CREATE TABLE experiments ({', '.join(exp_col_defs)})")

            conn.execute(
                """
                CREATE TABLE kv (
                    exp_id TEXT,
                    kind TEXT,
                    key TEXT,
                    num_val REAL,
                    text_val TEXT
                )
                """
            )
            conn.execute("CREATE INDEX idx_kv_exp ON kv(exp_id)")
            conn.execute("CREATE INDEX idx_kv_kind_key ON kv(kind, key)")

            run_col_defs = [f"{_quote_ident(c)} {t}" for c, t in CORE_EXPERIMENT_COLUMNS]
            for _, _, sql_col, sql_type in dynamic_cols:
                run_col_defs.append(f"{_quote_ident(sql_col)} {sql_type}")
            conn.execute(f"CREATE TABLE runs ({', '.join(run_col_defs)})")

            core_names = [c for c, _ in CORE_EXPERIMENT_COLUMNS]
            exp_insert_cols = core_names + ["params_json", "metrics_json", "live_json"]
            exp_placeholders = ", ".join("?" for _ in exp_insert_cols)
            exp_insert_sql = (
                f"INSERT INTO experiments ({', '.join(_quote_ident(c) for c in exp_insert_cols)}) "
                f"VALUES ({exp_placeholders})"
            )

            run_insert_cols = core_names + [sql_col for _, _, sql_col, _ in dynamic_cols]
            run_placeholders = ", ".join("?" for _ in run_insert_cols)
            run_insert_sql = (
                f"INSERT INTO runs ({', '.join(_quote_ident(c) for c in run_insert_cols)}) "
                f"VALUES ({run_placeholders})"
            )

            kv_rows: list[tuple[str, str, str, float | None, str | None]] = []
            for exp, kind_maps in exp_flats:
                core = _extract_core_values(exp)
                exp_id = core["id"]
                params = exp.get("params") if isinstance(exp.get("params"), dict) else {}
                metrics = exp.get("metrics") if isinstance(exp.get("metrics"), dict) else {}
                live = exp.get("live") if isinstance(exp.get("live"), dict) else {}

                exp_vals = [core[c] for c in core_names] + [
                    json.dumps(params, sort_keys=True, ensure_ascii=False),
                    json.dumps(metrics, sort_keys=True, ensure_ascii=False),
                    json.dumps(live, sort_keys=True, ensure_ascii=False),
                ]
                conn.execute(exp_insert_sql, exp_vals)

                run_vals: list[Any] = [core[c] for c in core_names]
                for kind, key, _, sql_type in dynamic_cols:
                    flat = kind_maps[kind]
                    if key not in flat or flat[key] is None:
                        run_vals.append(None)
                    else:
                        raw = flat[key]
                        if sql_type == "REAL" and _is_numeric(raw):
                            run_vals.append(float(raw))
                        else:
                            run_vals.append(_to_text(raw))
                conn.execute(run_insert_sql, run_vals)

                for kind in _KIND_ORDER:
                    for key, val in kind_maps[kind].items():
                        if val is None:
                            kv_rows.append((exp_id, kind, key, None, None))
                        elif _is_numeric(val):
                            kv_rows.append((exp_id, kind, key, float(val), str(val)))
                        else:
                            kv_rows.append((exp_id, kind, key, None, _to_text(val)))

            if kv_rows:
                conn.executemany(
                    "INSERT INTO kv (exp_id, kind, key, num_val, text_val) VALUES (?, ?, ?, ?, ?)",
                    kv_rows,
                )

            built_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            conn.executemany(
                "INSERT INTO _meta (key, value) VALUES (?, ?)",
                [
                    ("fingerprint", fingerprint),
                    ("root", str(Path(root).resolve())),
                    ("built_at", built_at),
                    ("schema_version", SCHEMA_VERSION),
                ],
            )
            conn.commit()

        os.replace(tmp_path, db_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def ensure_index(root: Path, force: bool = False) -> Path:
    """Ensure the disposable SQLite index for ``root`` is up to date."""
    resolved_root = Path(root).resolve()
    db_path = cache_db_path(resolved_root)
    fingerprint = _compute_fingerprint(resolved_root)

    if not force and _read_cached_fingerprint(db_path) == fingerprint:
        return db_path

    _build_index_db(resolved_root, db_path, fingerprint)
    return db_path


def query_sql(root: Path, sql: str) -> tuple[list[str], list[tuple[Any, ...]]]:
    """Execute a read-only SQL query against the disposable SQLite index."""
    db_path = ensure_index(root)
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        cur = conn.execute(sql)
        columns = [desc[0] for desc in cur.description] if cur.description else []
        rows = cur.fetchall()
    return columns, rows
