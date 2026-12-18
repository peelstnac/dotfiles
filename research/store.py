"""Core NFS-safe, brownfield-friendly file storage layer for `lab`."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile
from typing import Any

VALID_STATUSES: tuple[str, ...] = (
    "idea",
    "planned",
    "running",
    "done",
    "failed",
    "invalidated",
    "legacy",
)
VALID_TIERS: tuple[str, ...] = ("", "probe", "ablation", "claim")
VALID_VERDICTS: tuple[str, ...] = ("", "supports", "refutes", "inconclusive")

_EXP_ID_RE = re.compile(r"(?i)^exp[-_]?(\d+)$")
_EXP_DIR_RE = re.compile(r"(?i)^EXP-(\d+)$")
_INT_RE = re.compile(r"^[+-]\d+$")
_FLOAT_RE = re.compile(r"^[+-]?(?:(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?|\d+[eE][+-]?\d+)$")

_HYDRATED_ONLY_KEYS = frozenset(
    {
        "params",
        "metrics",
        "live",
        "has_curves",
        "has_samples",
        "has_table",
        "has_notes",
        "has_patch",
        "artifacts",
        "dir",
    }
)

_CHARTER_TEMPLATE = """# Research Charter

## Objective
<!-- What core hypothesis, capability, or scientific question is this project pursuing? -->

## Primary Metrics & Evaluation Protocol
<!-- Define primary metric(s), dataset/split conventions, and baseline fairness rules. -->

## Constraints & Guardrails
<!-- Compute budget, reproducibility rules, and non-negotiable constraints. -->
"""

_DECISIONS_TEMPLATE = """# Confirmed Decisions

Record confirmed conventions with `lab decide <scope> "<text>"`.
Mark obsolete entries with `[SUPERSEDED]` rather than deleting history.

"""


def utc_now() -> str:
    """Return current UTC timestamp in ISO-8601 format ending in `Z`."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_exp_id(exp_id: str) -> str:
    """Normalize numeric/EXP-prefixed IDs (e.g. `42`, `exp-42` -> `EXP-042`).

    Custom non-numeric IDs are preserved cleanly as stripped strings.
    """
    raw = str(exp_id).strip()
    if not raw:
        return ""
    if raw.isdigit():
        return f"EXP-{int(raw):03d}"
    match = _EXP_ID_RE.fullmatch(raw)
    if match:
        return f"EXP-{int(match.group(1)):03d}"
    return raw


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text to `path` via same-directory temp file + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def atomic_write_json(path: Path, data: Any) -> None:
    """Atomically write JSON with clean indentation and trailing newline."""
    payload = json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    atomic_write_text(path, payload)


def flatten_dict(d: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    """Flatten nested dictionaries using dot-separated keys."""
    if not isinstance(d, dict):
        return {}
    out: dict[str, Any] = {}
    for key, val in d.items():
        full_key = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(val, dict):
            if val:
                out.update(flatten_dict(val, prefix=full_key))
        else:
            out[full_key] = val
    return out


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON constant rejected: {token}")


def parse_kv_value(raw: str) -> Any:
    """Parse CLI `k=v` value strings into bool, int, float, JSON, None, or str."""
    if not isinstance(raw, str):
        return raw
    stripped = raw.strip()
    if stripped == "":
        return ""

    low = stripped.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "none"):
        return None

    try:
        return json.loads(stripped, parse_constant=_reject_json_constant)
    except ValueError:
        pass

    if _INT_RE.fullmatch(stripped):
        return int(stripped)
    if _FLOAT_RE.fullmatch(stripped):
        return float(stripped)

    return raw


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _resolve_cwd(cwd: Path | None) -> Path:
    if cwd is None:
        return Path.cwd().resolve()
    return Path(cwd).expanduser().resolve()


def find_git_info(cwd: Path | None = None) -> dict[str, Any]:
    """Inspect git repository state for `cwd`.

    Returns:
        {"in_git": bool, "common_dir": str|None, "toplevel": str|None,
         "branch": str, "sha": str, "dirty": bool}
    """
    empty: dict[str, Any] = {
        "in_git": False,
        "common_dir": None,
        "toplevel": None,
        "branch": "",
        "sha": "",
        "dirty": False,
    }
    work_dir = _resolve_cwd(cwd)
    if not work_dir.exists():
        return empty

    res_common = _run_git(["rev-parse", "--git-common-dir"], work_dir)
    if res_common is None or res_common.returncode != 0:
        return empty

    raw_common = res_common.stdout.strip()
    if not raw_common:
        return empty
    common_path = Path(raw_common)
    if not common_path.is_absolute():
        common_path = work_dir / common_path
    common_dir = str(common_path.resolve())

    toplevel: str | None = None
    res_top = _run_git(["rev-parse", "--show-toplevel"], work_dir)
    if res_top is not None and res_top.returncode == 0:
        raw_top = res_top.stdout.strip()
        if raw_top:
            toplevel = str(Path(raw_top).resolve())

    branch = ""
    res_branch = _run_git(["symbolic-ref", "--quiet", "--short", "HEAD"], work_dir)
    if res_branch is not None and res_branch.returncode == 0:
        branch = res_branch.stdout.strip()

    sha = ""
    res_sha = _run_git(["rev-parse", "--verify", "HEAD"], work_dir)
    if res_sha is not None and res_sha.returncode == 0:
        sha = res_sha.stdout.strip()

    dirty = False
    if toplevel is not None:
        res_status = _run_git(["status", "--porcelain"], Path(toplevel))
        if res_status is not None and res_status.returncode == 0:
            dirty = bool(res_status.stdout.strip())

    return {
        "in_git": True,
        "common_dir": common_dir,
        "toplevel": toplevel,
        "branch": branch,
        "sha": sha,
        "dirty": dirty,
    }


def list_git_worktrees(cwd: Path | None = None) -> list[dict[str, Any]]:
    """Parse `git worktree list --porcelain` for the repository containing `cwd`.

    Returns a list of dicts:
        [{"path": str, "head": str, "branch": str, "bare": bool,
          "is_main": bool, "prunable": bool}]
    """
    work_dir = _resolve_cwd(cwd)
    if not work_dir.exists():
        return []
    res = _run_git(["worktree", "list", "--porcelain"], work_dir)
    if res is None or res.returncode != 0:
        return []

    worktrees: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    def flush() -> None:
        nonlocal current
        if current is not None and current.get("path"):
            current["is_main"] = len(worktrees) == 0
            worktrees.append(current)
        current = None

    for raw_line in res.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            flush()
            continue
        if line.startswith("worktree "):
            flush()
            wt_path = line[len("worktree ") :].strip()
            resolved_path = str(Path(wt_path).resolve())
            current = {
                "path": resolved_path,
                "head": "",
                "branch": "",
                "bare": False,
                "is_main": False,
                "prunable": False,
            }
        elif current is not None:
            if line.startswith("HEAD "):
                head_val = line[len("HEAD ") :].strip()
                if head_val != "(bare)":
                    current["head"] = head_val
            elif line.startswith("branch "):
                ref = line[len("branch ") :].strip()
                if ref.startswith("refs/heads/"):
                    ref = ref[len("refs/heads/") :]
                current["branch"] = ref
            elif line == "bare":
                current["bare"] = True
            elif line == "detached":
                current["branch"] = ""
            elif line == "prunable" or line.startswith("prunable "):
                current["prunable"] = True

    flush()
    return worktrees


def _read_first_line_path(marker: Path, relative_to: Path) -> Path | None:
    try:
        text = marker.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        cleaned = line.strip()
        if cleaned:
            target = Path(cleaned).expanduser()
            if not target.is_absolute():
                target = relative_to / target
            return target.resolve()
    return None


def resolve_root(cwd: Path | None = None, explicit: str | Path | None = None) -> Path:
    """Resolve the active research ledger root directory.

    Precedence:
    1) `explicit` arg or `RESEARCH_ROOT` env var
    2) Walk upward from `cwd` for `.research-root` file or `.research/` dir
    3) If in git repo: `<git-common-dir>/research.link` target if present,
       else `<git-common-dir>/research`
    4) Non-git fallback: `<cwd>/.research`
    """
    base_cwd = _resolve_cwd(cwd)

    if explicit is not None and str(explicit).strip():
        target = Path(str(explicit).strip()).expanduser()
        if not target.is_absolute():
            target = base_cwd / target
        return target.resolve()

    env_root = os.environ.get("RESEARCH_ROOT", "").strip()
    if env_root:
        target = Path(env_root).expanduser()
        if not target.is_absolute():
            target = base_cwd / target
        return target.resolve()

    cur = base_cwd
    while True:
        marker = cur / ".research-root"
        if marker.is_file():
            linked = _read_first_line_path(marker, cur)
            if linked is not None:
                return linked
        dot_dir = cur / ".research"
        if dot_dir.is_dir():
            return dot_dir.resolve()
        if cur.parent == cur:
            break
        cur = cur.parent

    git_info = find_git_info(base_cwd)
    if git_info["in_git"] and git_info["common_dir"]:
        common_dir = Path(git_info["common_dir"])
        link_file = common_dir / "research.link"
        if link_file.is_file():
            linked = _read_first_line_path(link_file, common_dir)
            if linked is not None:
                return linked
        return (common_dir / "research").resolve()

    return (base_cwd / ".research").resolve()


def is_initialized(root: Path) -> bool:
    """Return True if `root` has been initialized as a research project."""
    return (Path(root) / "experiments").is_dir()


def init_project(
    cwd: Path | None = None,
    target_dir: str | Path | None = None,
    link_git: bool = True,
) -> Path:
    """Idempotently initialize a research ledger directory.

    Creates `charter.md`, `decisions.md`, `experiments/`, and `extractors/`.
    If `target_dir` is provided inside a git repo and `link_git=True`, writes
    `<git-common-dir>/research.link` pointing to the resolved `target_dir`.
    """
    base_cwd = _resolve_cwd(cwd)
    if target_dir is not None and str(target_dir).strip():
        target = Path(str(target_dir).strip()).expanduser()
        if not target.is_absolute():
            target = base_cwd / target
        root = target.resolve()
    else:
        root = resolve_root(cwd=base_cwd)

    root.mkdir(parents=True, exist_ok=True)
    (root / "experiments").mkdir(parents=True, exist_ok=True)
    (root / "extractors").mkdir(parents=True, exist_ok=True)

    charter_path = root / "charter.md"
    if not charter_path.exists():
        atomic_write_text(charter_path, _CHARTER_TEMPLATE)

    decisions_path = root / "decisions.md"
    if not decisions_path.exists():
        atomic_write_text(decisions_path, _DECISIONS_TEMPLATE)

    if target_dir is not None and str(target_dir).strip() and link_git:
        git_info = find_git_info(base_cwd)
        if git_info["in_git"] and git_info["common_dir"]:
            link_file = Path(git_info["common_dir"]) / "research.link"
            atomic_write_text(link_file, f"{root}\n")

    return root


def default_env_path() -> Path:
    """Return host environment preconditions file path (`env.json`)."""
    override = os.environ.get("RESEARCH_ENV_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "research" / "env.json"
    return Path.home() / ".config" / "research" / "env.json"


def load_env_config(path: Path | None = None) -> tuple[Path, dict[str, Any]]:
    """Load host environment preconditions from `env.json`."""
    env_path = Path(path).expanduser() if path is not None else default_env_path()
    default_data: dict[str, Any] = {
        "environment": "",
        "updated_at": "",
        "capabilities": {},
    }
    if not env_path.is_file():
        return env_path, default_data

    try:
        raw = json.loads(env_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return env_path, default_data

    if not isinstance(raw, dict):
        return env_path, default_data

    data = dict(raw)
    if not isinstance(data.get("environment"), str):
        data["environment"] = ""
    if not isinstance(data.get("updated_at"), str):
        data["updated_at"] = ""
    if not isinstance(data.get("capabilities"), dict):
        data["capabilities"] = {}
    return env_path, data


def save_env_config(data: dict[str, Any], path: Path | None = None) -> Path:
    """Persist host environment preconditions atomically to `env.json`."""
    env_path = Path(path).expanduser() if path is not None else default_env_path()
    payload = dict(data)
    payload.setdefault("environment", "")
    payload.setdefault("capabilities", {})
    payload["updated_at"] = utc_now()
    atomic_write_json(env_path, payload)
    return env_path


def set_env_capability(
    capability: str,
    *,
    status: str | None = None,
    skill: str | None = None,
    doc: str | None = None,
    notes: str | None = None,
    cost_gate: str | None = None,
    environment: str | None = None,
    path: Path | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Create or update a host capability binding in `env.json`."""
    cap_name = capability.strip()
    if not cap_name:
        raise ValueError("Capability name cannot be empty.")

    env_path, data = load_env_config(path=path)
    caps = dict(data.get("capabilities") or {})
    entry = dict(caps.get(cap_name) or {})

    if status is not None:
        entry["status"] = status
    if skill is not None:
        entry["skill"] = skill
    if doc is not None:
        entry["doc"] = doc
    if notes is not None:
        entry["notes"] = notes
    if cost_gate is not None:
        entry["cost_gate"] = cost_gate
    entry["updated_at"] = utc_now()

    caps[cap_name] = entry
    data["capabilities"] = caps
    if environment is not None:
        data["environment"] = environment

    save_env_config(data, path=env_path)
    return env_path, data


def allocate_exp_id(root: Path) -> tuple[str, Path]:
    """Claim the next numeric `EXP-NNN` directory atomically using `os.mkdir`."""
    exp_root = Path(root) / "experiments"
    exp_root.mkdir(parents=True, exist_ok=True)

    next_num = 1
    while True:
        max_existing = 0
        try:
            for entry in exp_root.iterdir():
                match = _EXP_DIR_RE.fullmatch(entry.name)
                if match:
                    num = int(match.group(1))
                    if num > max_existing:
                        max_existing = num
        except OSError:
            pass

        candidate = max(next_num, max_existing + 1)
        exp_id = f"EXP-{candidate:03d}"
        exp_dir = exp_root / exp_id
        try:
            os.mkdir(exp_dir)
            return exp_id, exp_dir
        except FileExistsError:
            next_num = candidate + 1


def _safe_exp_dir(root: Path, exp_id: str) -> Path:
    """Resolve an existing experiment directory safely within `<root>/experiments`."""
    experiments_dir = (Path(root) / "experiments").resolve()
    raw = str(exp_id).strip()
    if not raw or "/" in raw or "\\" in raw or raw in (".", ".."):
        raise FileNotFoundError(f"Experiment not found: {exp_id}")

    norm = normalize_exp_id(raw)
    candidates = [norm] if norm == raw else [norm, raw]
    for name in candidates:
        if not name or "/" in name or "\\" in name or name in (".", ".."):
            continue
        candidate = (experiments_dir / name).resolve()
        if not candidate.is_relative_to(experiments_dir) or candidate == experiments_dir:
            continue
        if (candidate / "exp.json").is_file():
            return candidate
    raise FileNotFoundError(f"Experiment not found: {exp_id}")


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _deep_merge(base: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, val in updates.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = val
    return merged


def _coerce_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value)


def _coerce_str_list(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, list):
        return [str(item) for item in value if item is not None]
    return [str(value)]


def create_experiment(
    root: Path,
    title: str,
    *,
    thread: str = "",
    parent: str = "",
    status: str = "idea",
    tier: str = "",
    decision_rule: str = "",
    cost: str = "",
    assumptions: list[str] | None = None,
    command: str = "",
    host: str = "",
    output_dir: str = "",
    job_id: str = "",
    telemetry_url: str = "",
    legacy_source: str = "",
    tags: list[str] | None = None,
    params: dict[str, Any] | None = None,
    metrics: dict[str, Any] | None = None,
    notes: str = "",
    cwd: Path | None = None,
    capture_git: bool = True,
) -> dict[str, Any]:
    """Create a new experiment record with an atomically claimed `EXP-NNN` ID."""
    clean_title = str(title).strip()
    if not clean_title:
        raise ValueError("Experiment title cannot be empty.")
    if status not in VALID_STATUSES:
        raise ValueError(f"Invalid status {status!r}; expected one of {VALID_STATUSES}")
    if tier not in VALID_TIERS:
        raise ValueError(f"Invalid tier {tier!r}; expected one of {VALID_TIERS}")

    root_path = Path(root)
    exp_id, exp_dir = allocate_exp_id(root_path)

    git_info = (
        find_git_info(cwd)
        if capture_git
        else {
            "in_git": False,
            "common_dir": None,
            "toplevel": None,
            "branch": "",
            "sha": "",
            "dirty": False,
        }
    )

    clean_host = str(host).strip() if host else ""
    if not clean_host:
        try:
            clean_host = socket.gethostname()
        except OSError:
            clean_host = ""

    now = utc_now()
    norm_parent = normalize_exp_id(parent) if parent and str(parent).strip() else ""

    exp_meta: dict[str, Any] = {
        "id": exp_id,
        "title": clean_title,
        "thread": thread.strip() if thread else "",
        "parent": norm_parent,
        "status": status,
        "tier": tier,
        "created_at": now,
        "updated_at": now,
        "decision_rule": decision_rule,
        "cost": cost,
        "assumptions": _coerce_str_list(assumptions),
        "tags": _coerce_str_list(tags),
        "worktree": git_info["toplevel"] or "",
        "branch": git_info["branch"],
        "git_sha": git_info["sha"],
        "git_dirty": bool(git_info["dirty"]),
        "command": command,
        "host": clean_host,
        "output_dir": str(output_dir).strip() if output_dir else "",
        "job_id": job_id,
        "telemetry_url": telemetry_url,
        "verdict": "",
        "takeaway": "",
        "invalidated_reason": "",
        "superseded_by": "",
        "legacy_source": legacy_source,
    }

    atomic_write_json(exp_dir / "exp.json", exp_meta)

    if params:
        atomic_write_json(exp_dir / "params.json", dict(params))
    if metrics:
        atomic_write_json(exp_dir / "metrics.json", dict(metrics))
    if notes:
        text = notes if notes.endswith("\n") else notes + "\n"
        atomic_write_text(exp_dir / "notes.md", text)

    return load_experiment(root_path, exp_id)


def load_experiment(root: Path, exp_id: str) -> dict[str, Any]:
    """Load and hydrate an experiment directory into a normalized dictionary.

    Brownfield-safe: only `id` and `title` are required in `exp.json`; all other
    fields receive clean defaults and extra keys are preserved.
    """
    exp_dir = _safe_exp_dir(Path(root), exp_id)
    exp_file = exp_dir / "exp.json"
    raw = json.loads(exp_file.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {exp_file}")
    if "id" not in raw or "title" not in raw:
        raise ValueError(f"Missing required 'id' or 'title' in {exp_file}")

    created_at = _coerce_str(raw.get("created_at"), "")
    updated_at = _coerce_str(raw.get("updated_at"), "") or created_at

    hydrated: dict[str, Any] = dict(raw)
    hydrated.update(
        {
            "id": _coerce_str(raw.get("id"), exp_dir.name),
            "title": _coerce_str(raw.get("title"), ""),
            "thread": _coerce_str(raw.get("thread"), ""),
            "parent": _coerce_str(raw.get("parent"), ""),
            "status": _coerce_str(raw.get("status"), "idea") or "idea",
            "tier": _coerce_str(raw.get("tier"), ""),
            "created_at": created_at,
            "updated_at": updated_at,
            "decision_rule": _coerce_str(raw.get("decision_rule"), ""),
            "cost": _coerce_str(raw.get("cost"), ""),
            "assumptions": _coerce_str_list(raw.get("assumptions")),
            "tags": _coerce_str_list(raw.get("tags")),
            "worktree": _coerce_str(raw.get("worktree"), ""),
            "branch": _coerce_str(raw.get("branch"), ""),
            "git_sha": _coerce_str(raw.get("git_sha"), ""),
            "git_dirty": bool(raw.get("git_dirty", False)),
            "command": _coerce_str(raw.get("command"), ""),
            "host": _coerce_str(raw.get("host"), ""),
            "output_dir": _coerce_str(raw.get("output_dir"), ""),
            "job_id": _coerce_str(raw.get("job_id"), ""),
            "telemetry_url": _coerce_str(raw.get("telemetry_url"), ""),
            "verdict": _coerce_str(raw.get("verdict"), ""),
            "takeaway": _coerce_str(raw.get("takeaway"), ""),
            "invalidated_reason": _coerce_str(raw.get("invalidated_reason"), ""),
            "superseded_by": _coerce_str(raw.get("superseded_by"), ""),
            "legacy_source": _coerce_str(raw.get("legacy_source"), ""),
        }
    )

    inline_params = raw.get("params") if isinstance(raw.get("params"), dict) else {}
    inline_metrics = raw.get("metrics") if isinstance(raw.get("metrics"), dict) else {}
    inline_live = raw.get("live") if isinstance(raw.get("live"), dict) else {}

    hydrated["params"] = _deep_merge(inline_params, _read_json_dict(exp_dir / "params.json"))
    hydrated["metrics"] = _deep_merge(inline_metrics, _read_json_dict(exp_dir / "metrics.json"))
    hydrated["live"] = _deep_merge(inline_live, _read_json_dict(exp_dir / "live.json"))

    hydrated["has_curves"] = (exp_dir / "curves.jsonl").is_file()
    hydrated["has_samples"] = (exp_dir / "samples.jsonl").is_file()
    hydrated["has_table"] = (exp_dir / "table.csv").is_file()
    hydrated["has_notes"] = (exp_dir / "notes.md").is_file()
    hydrated["has_patch"] = (exp_dir / "git.patch").is_file()

    artifacts_dir = exp_dir / "artifacts"
    if artifacts_dir.is_dir():
        hydrated["artifacts"] = sorted(
            p.relative_to(artifacts_dir).as_posix()
            for p in artifacts_dir.rglob("*")
            if p.is_file()
        )
    else:
        hydrated["artifacts"] = []

    hydrated["dir"] = str(exp_dir)
    return hydrated


def update_experiment(
    root: Path,
    exp_id: str,
    *,
    fields: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    metrics: dict[str, Any] | None = None,
    live: dict[str, Any] | None = None,
    notes: str | None = None,
    append_notes: bool = False,
    capture_git_patch: bool = False,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """Update experiment metadata, params, metrics, live telemetry, notes, or git patch."""
    root_path = Path(root)
    exp_dir = _safe_exp_dir(root_path, exp_id)
    exp_file = exp_dir / "exp.json"
    raw = json.loads(exp_file.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {exp_file}")

    if fields:
        for key, value in fields.items():
            if value is None or key in _HYDRATED_ONLY_KEYS or key == "id":
                continue
            if key == "status" and value not in VALID_STATUSES:
                raise ValueError(f"Invalid status {value!r}; expected one of {VALID_STATUSES}")
            if key == "tier" and value not in VALID_TIERS:
                raise ValueError(f"Invalid tier {value!r}; expected one of {VALID_TIERS}")
            if key == "verdict" and value not in VALID_VERDICTS:
                raise ValueError(f"Invalid verdict {value!r}; expected one of {VALID_VERDICTS}")
            if key in ("parent", "superseded_by"):
                raw[key] = normalize_exp_id(str(value)) if str(value).strip() else ""
            elif key in ("assumptions", "tags"):
                raw[key] = _coerce_str_list(value)
            elif key == "git_dirty":
                raw[key] = bool(value)
            elif key == "title":
                cleaned = str(value).strip()
                if not cleaned:
                    raise ValueError("Experiment title cannot be empty.")
                raw[key] = cleaned
            elif key in ("host", "output_dir"):
                raw[key] = str(value).strip()
            else:
                raw[key] = value

    raw["updated_at"] = utc_now()
    atomic_write_json(exp_file, raw)

    if params is not None:
        existing_params = _read_json_dict(exp_dir / "params.json")
        atomic_write_json(exp_dir / "params.json", _deep_merge(existing_params, params))

    if metrics is not None:
        existing_metrics = _read_json_dict(exp_dir / "metrics.json")
        atomic_write_json(exp_dir / "metrics.json", _deep_merge(existing_metrics, metrics))

    if live is not None:
        existing_live = _read_json_dict(exp_dir / "live.json")
        atomic_write_json(exp_dir / "live.json", _deep_merge(existing_live, live))

    if notes is not None:
        notes_path = exp_dir / "notes.md"
        if append_notes and notes_path.is_file():
            existing_notes = notes_path.read_text(encoding="utf-8")
            if existing_notes.strip():
                combined = existing_notes.rstrip("\n") + "\n\n" + notes.lstrip("\n")
            else:
                combined = notes
            if combined and not combined.endswith("\n"):
                combined += "\n"
            atomic_write_text(notes_path, combined)
        else:
            out_notes = notes if (not notes or notes.endswith("\n")) else notes + "\n"
            atomic_write_text(notes_path, out_notes)

    if capture_git_patch:
        git_cwd: Path | None = None
        if cwd is not None:
            git_cwd = _resolve_cwd(cwd)
        elif raw.get("worktree") and Path(str(raw["worktree"])).is_dir():
            git_cwd = Path(str(raw["worktree"])).resolve()
        else:
            git_cwd = Path.cwd().resolve()

        git_info = find_git_info(git_cwd)
        if git_info["in_git"] and git_info["toplevel"]:
            repo_dir = Path(git_info["toplevel"])
            res = _run_git(["diff", "HEAD"], repo_dir)
            if res is None or res.returncode != 0:
                res = _run_git(["diff"], repo_dir)
            if res is not None and res.returncode == 0:
                atomic_write_text(exp_dir / "git.patch", res.stdout)

    return load_experiment(root_path, raw.get("id") or exp_dir.name)


def invalidate_experiment(
    root: Path,
    exp_id: str,
    reason: str,
    superseded_by: str = "",
) -> dict[str, Any]:
    """Mark an experiment as `invalidated` with an explicit reason."""
    clean_reason = str(reason).strip()
    if not clean_reason:
        raise ValueError("Invalidation reason cannot be empty.")
    norm_sup = normalize_exp_id(superseded_by) if superseded_by and str(superseded_by).strip() else ""
    return update_experiment(
        root,
        exp_id,
        fields={
            "status": "invalidated",
            "invalidated_reason": clean_reason,
            "superseded_by": norm_sup,
        },
    )


def _exp_sort_key(exp: dict[str, Any]) -> tuple[int, int, str]:
    exp_id = str(exp.get("id", ""))
    match = _EXP_DIR_RE.fullmatch(exp_id)
    if match:
        return (0, int(match.group(1)), exp_id)
    return (1, 0, exp_id)


def list_experiments(root: Path) -> list[dict[str, Any]]:
    """List all hydrated experiments sorted by numeric EXP id then id string."""
    exp_root = Path(root) / "experiments"
    if not exp_root.is_dir():
        return []

    experiments: list[dict[str, Any]] = []
    for entry in exp_root.iterdir():
        if not entry.is_dir():
            continue
        if not (entry / "exp.json").is_file():
            continue
        experiments.append(load_experiment(Path(root), entry.name))

    experiments.sort(key=_exp_sort_key)
    return experiments


def append_decision(
    root: Path,
    scope: str,
    text: str,
    supersede: str = "",
) -> str:
    """Append a dated decision entry to `<root>/decisions.md` atomically.

    If `supersede` is non-empty, atomically prefixes any matching active line(s)
    in the same `[scope]` with `[SUPERSEDED] ` before appending the new entry.
    """
    clean_scope = str(scope).strip()
    clean_text = str(text).strip()
    clean_supersede = str(supersede).strip() if supersede else ""
    if not clean_scope:
        raise ValueError("Decision scope cannot be empty.")
    if not clean_text:
        raise ValueError("Decision text cannot be empty.")

    root_path = Path(root)
    root_path.mkdir(parents=True, exist_ok=True)
    decisions_path = root_path / "decisions.md"

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    entry = f"- [{today}] [{clean_scope}] {clean_text}"

    if decisions_path.is_file():
        existing = decisions_path.read_text(encoding="utf-8")
        if clean_supersede:
            scope_token = f"[{clean_scope.lower()}]"
            match_token = clean_supersede.lower()
            rewritten: list[str] = []
            for raw_line in existing.splitlines():
                stripped = raw_line.strip()
                low = stripped.lower()
                if (
                    stripped
                    and not stripped.startswith("#")
                    and "[superseded]" not in low
                    and scope_token in low
                    and match_token in low
                ):
                    indent = raw_line[: len(raw_line) - len(raw_line.lstrip())]
                    if stripped.startswith("- "):
                        rewritten.append(f"{indent}- [SUPERSEDED] {stripped[2:]}")
                    elif stripped.startswith("* "):
                        rewritten.append(f"{indent}* [SUPERSEDED] {stripped[2:]}")
                    else:
                        rewritten.append(f"{indent}[SUPERSEDED] {stripped}")
                else:
                    rewritten.append(raw_line)
            existing = "\n".join(rewritten)
            if existing:
                existing += "\n"
        if existing and not existing.endswith("\n"):
            existing += "\n"
        updated = existing + entry + "\n"
    else:
        updated = _DECISIONS_TEMPLATE + entry + "\n"

    atomic_write_text(decisions_path, updated)
    return entry
