"""Command-line interface for `lab` research infrastructure.

Python 3.9-3.15 stdlib only.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Sequence

from research.brief import build_brief, build_review_context
from research.index import query_sql
from research.query import format_list, format_table, query_table
from research.store import (
    VALID_STATUSES,
    VALID_TIERS,
    VALID_VERDICTS,
    append_decision,
    create_experiment,
    init_project,
    invalidate_experiment,
    is_initialized,
    list_experiments,
    list_git_worktrees,
    load_env_config,
    load_experiment,
    parse_kv_value,
    resolve_root,
    set_env_capability,
    update_experiment,
)


def _normalize_argv(argv: Sequence[str]) -> list[str]:
    """Allow negative-prefixed sort specs like ``--sort -acc`` without requiring ``=``."""
    out: list[str] = []
    i = 0
    n = len(argv)
    while i < n:
        tok = argv[i]
        if tok == "--sort" and i + 1 < n:
            nxt = argv[i + 1]
            if nxt.startswith("-") and nxt not in ("-h", "--help"):
                out.append(f"--sort={nxt}")
                i += 2
                continue
        out.append(tok)
        i += 1
    return out


def _parse_kv_pairs(pairs: Sequence[str] | None, *, flag_name: str) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for item in pairs or []:
        if "=" not in item:
            raise ValueError(f"Invalid {flag_name} argument {item!r}; expected key=value.")
        key, raw_val = item.split("=", 1)
        key = key.strip()
        if not key:
            raise ValueError(f"Empty key in {flag_name} argument {item!r}.")
        result[key] = parse_kv_value(raw_val)
    return result


def _load_json_dict(path_str: str | None, *, flag_name: str) -> dict[str, Any]:
    if not path_str:
        return {}
    path = Path(path_str)
    if not path.is_file():
        raise FileNotFoundError(f"{flag_name} not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{flag_name} must contain a JSON object: {path}")
    return data


def _require_initialized(root: Path) -> Path:
    if not is_initialized(root):
        raise FileNotFoundError(
            f"Research root is not initialized at {root}. Run 'lab init' first."
        )
    return root


def _resolve_cli_root(args: argparse.Namespace) -> Path:
    return resolve_root(cwd=Path.cwd(), explicit=getattr(args, "root", None))


def _format_env_display(env_path: Path, env: dict[str, Any]) -> str:
    lines: list[str] = [f"Env config: {env_path}"]
    environment = env.get("environment") or ""
    cost_gate = env.get("cost_gate") or ""
    if environment:
        lines.append(f"Environment: {environment}")
    if cost_gate:
        lines.append(f"Cost gate: {cost_gate}")

    caps = env.get("capabilities") if isinstance(env.get("capabilities"), dict) else {}
    if not caps:
        lines.append("Capabilities: (none configured)")
    else:
        lines.append("Capabilities:")
        for cap_name in sorted(caps.keys()):
            entry = caps[cap_name]
            if not isinstance(entry, dict):
                lines.append(f"  - {cap_name}: {entry}")
                continue
            status = entry.get("status") or "UNSET"
            parts = [f"status={status}"]
            if entry.get("skill"):
                parts.append(f"skill={entry['skill']}")
            if entry.get("doc"):
                parts.append(f"doc={entry['doc']}")
            if entry.get("cost_gate"):
                parts.append(f"cost_gate={entry['cost_gate']}")
            if entry.get("notes"):
                parts.append(f"notes={entry['notes']}")
            lines.append(f"  - {cap_name}: {', '.join(parts)}")
    return "\n".join(lines)


def _format_exp_show(exp: dict[str, Any]) -> str:
    lines: list[str] = []
    exp_id = exp.get("id", "?")
    title = exp.get("title", "")
    status = exp.get("status", "")
    tier = exp.get("tier", "")
    header = f"{exp_id}: {title}"
    lines.append(header)
    lines.append("=" * min(len(header), 80))

    meta_pairs = [
        ("Status", status),
        ("Tier", tier),
        ("Thread", exp.get("thread")),
        ("Parent", exp.get("parent")),
        ("Verdict", exp.get("verdict")),
        ("Takeaway", exp.get("takeaway")),
        ("Decision rule", exp.get("decision_rule")),
        ("Cost", exp.get("cost")),
        ("Created", exp.get("created_at")),
        ("Updated", exp.get("updated_at")),
        ("Invalidated reason", exp.get("invalidated_reason")),
        ("Superseded by", exp.get("superseded_by")),
        ("Legacy source", exp.get("legacy_source")),
        ("Directory", exp.get("dir")),
    ]
    for label, val in meta_pairs:
        if val not in (None, "", []):
            lines.append(f"{label}: {val}")

    assumptions = exp.get("assumptions")
    if isinstance(assumptions, list) and assumptions:
        lines.append("Assumptions:")
        for a in assumptions:
            lines.append(f"  - {a}")

    tags = exp.get("tags")
    if isinstance(tags, list) and tags:
        lines.append(f"Tags: {', '.join(str(t) for t in tags)}")

    git_info = exp.get("git") if isinstance(exp.get("git"), dict) else {}
    worktree = exp.get("worktree") or git_info.get("worktree") or git_info.get("toplevel") or ""
    branch = exp.get("branch") or git_info.get("branch") or ""
    git_sha = exp.get("git_sha") or git_info.get("sha") or ""
    git_dirty = exp.get("git_dirty") if exp.get("git_dirty") is not None else git_info.get("dirty")
    prov_pairs = [
        ("Worktree", worktree),
        ("Branch", branch),
        ("Git SHA", f"{git_sha}{' (dirty)' if git_dirty else ''}" if git_sha else ""),
        ("Host", exp.get("host")),
        ("Job ID", exp.get("job_id")),
        ("Output dir", exp.get("output_dir")),
        ("Command", exp.get("command")),
        ("Telemetry", exp.get("telemetry_url")),
    ]
    prov_lines = [f"  {k}: {v}" for k, v in prov_pairs if v not in (None, "")]
    if prov_lines:
        lines.append("Provenance:")
        lines.extend(prov_lines)

    for section_label, key in (("Params", "params"), ("Metrics", "metrics"), ("Live", "live")):
        mapping = exp.get(key)
        if isinstance(mapping, dict) and mapping:
            lines.append(f"{section_label}:")
            lines.append("  " + json.dumps(mapping, sort_keys=True, ensure_ascii=False))

    present_files: list[str] = []
    for flag_key, fname in (
        ("has_curves", "curves.jsonl"),
        ("has_samples", "samples.jsonl"),
        ("has_table", "table.csv"),
        ("has_notes", "notes.md"),
        ("has_patch", "git.patch"),
    ):
        if exp.get(flag_key):
            present_files.append(fname)
    if present_files:
        lines.append(f"Files: {', '.join(present_files)}")

    artifacts = exp.get("artifacts")
    if isinstance(artifacts, list) and artifacts:
        lines.append(f"Artifacts ({len(artifacts)}): {', '.join(artifacts)}")

    exp_dir = exp.get("dir")
    if exp.get("has_notes") and exp_dir:
        notes_path = Path(str(exp_dir)) / "notes.md"
        if notes_path.is_file():
            notes_text = notes_path.read_text(encoding="utf-8", errors="replace").strip()
            if notes_text:
                lines.append("")
                lines.append("Notes:")
                lines.append(notes_text)

    return "\n".join(lines)


def _cmd_init(args: argparse.Namespace) -> int:
    target = args.dir if args.dir is not None else getattr(args, "root", None)
    root = init_project(
        cwd=Path.cwd(),
        target_dir=target,
        link_git=not args.no_git_link,
    )
    print(f"Initialized lab research root: {root}")
    return 0


def _cmd_env(args: argparse.Namespace) -> int:
    sub = getattr(args, "env_cmd", None)
    if sub is None or sub == "show":
        env_path, env = load_env_config()
        if getattr(args, "json", False):
            print(json.dumps({"path": str(env_path), "env": env}, indent=2, ensure_ascii=False))
        else:
            print(_format_env_display(env_path, env))
        return 0

    if sub == "set":
        env_path, env = set_env_capability(
            args.capability,
            status=args.status,
            skill=args.skill,
            doc=args.doc,
            notes=args.notes,
            cost_gate=args.cost_gate,
            environment=args.environment,
        )
        print(f"Updated capability '{args.capability}' in {env_path}")
        print(_format_env_display(env_path, env))
        return 0

    raise ValueError(f"Unknown env action: {sub!r}")


def _cmd_decide(args: argparse.Namespace) -> int:
    root = _require_initialized(_resolve_cli_root(args))
    text = " ".join(args.text).strip()
    if not text:
        raise ValueError("Decision text cannot be empty.")
    entry = append_decision(root, args.scope, text, supersede=args.supersede or "")
    print(entry)
    return 0


def _cmd_brief(args: argparse.Namespace) -> int:
    root = _resolve_cli_root(args)
    text = build_brief(
        root,
        thread=args.thread or "",
        cwd=Path.cwd(),
        max_recent=args.max_recent,
    )
    print(text)
    return 0


def _cmd_new(args: argparse.Namespace) -> int:
    root = _require_initialized(_resolve_cli_root(args))
    params = _parse_kv_pairs(args.param, flag_name="--param")
    metrics = _parse_kv_pairs(args.metric, flag_name="--metric")
    exp = create_experiment(
        root,
        args.title,
        thread=args.thread or "",
        parent=args.parent or "",
        status=args.status,
        tier=args.tier or "",
        decision_rule=args.decision_rule or "",
        cost=args.cost or "",
        assumptions=args.assumption,
        command=args.command or "",
        host=args.host or "",
        job_id=args.job_id or "",
        telemetry_url=args.telemetry_url or "",
        output_dir=args.output_dir or "",
        legacy_source=args.legacy_source or "",
        tags=args.tag,
        params=params or None,
        metrics=metrics or None,
        notes=args.notes or "",
        cwd=Path.cwd(),
    )
    print(f"Created {exp['id']}: {exp['title']} [{exp['status']}] ({exp.get('dir', '')})")
    return 0


def _cmd_log(args: argparse.Namespace) -> int:
    root = _require_initialized(_resolve_cli_root(args))
    fields: dict[str, Any] = {}
    for attr in (
        "status",
        "tier",
        "title",
        "thread",
        "parent",
        "verdict",
        "takeaway",
        "command",
        "host",
        "job_id",
        "telemetry_url",
        "output_dir",
        "decision_rule",
        "cost",
    ):
        val = getattr(args, attr, None)
        if val is not None:
            fields[attr] = val

    params = _load_json_dict(args.params_file, flag_name="--params-file")
    params.update(_parse_kv_pairs(args.param, flag_name="--param"))

    metrics = _load_json_dict(args.metrics_file, flag_name="--metrics-file")
    metrics.update(_parse_kv_pairs(args.metric, flag_name="--metric"))

    live = _load_json_dict(args.live_file, flag_name="--live-file")
    live.update(_parse_kv_pairs(args.live, flag_name="--live"))

    exp = update_experiment(
        root,
        args.id,
        fields=fields or None,
        params=params or None,
        metrics=metrics or None,
        live=live or None,
        notes=args.notes,
        append_notes=args.append_notes,
        capture_git_patch=args.capture_patch,
        cwd=Path.cwd(),
    )
    print(f"Updated {exp['id']}: {exp['title']} [{exp['status']}]")
    return 0


def _cmd_invalidate(args: argparse.Namespace) -> int:
    root = _require_initialized(_resolve_cli_root(args))
    exp = invalidate_experiment(
        root,
        args.id,
        reason=args.reason,
        superseded_by=args.superseded_by or "",
    )
    sup = f" (superseded by {exp['superseded_by']})" if exp.get("superseded_by") else ""
    print(f"Invalidated {exp['id']}: {exp.get('invalidated_reason', '')}{sup}")
    return 0


def _cmd_ls(args: argparse.Namespace) -> int:
    root = _require_initialized(_resolve_cli_root(args))
    experiments = list_experiments(root)

    status_set: set[str] | None = None
    if args.status:
        status_set = {s.strip() for s in args.status.split(",") if s.strip()}
    explicit_invalidated = bool(status_set and "invalidated" in status_set)

    filtered: list[dict[str, Any]] = []
    for exp in experiments:
        st = str(exp.get("status") or "")
        if st == "invalidated" and not args.include_invalidated and not explicit_invalidated:
            continue
        if args.thread and str(exp.get("thread") or "") != args.thread:
            continue
        if status_set is not None and st not in status_set:
            continue
        filtered.append(exp)

    worktrees: list[dict[str, Any]] | None = None
    if args.by == "worktrees":
        try:
            worktrees = list_git_worktrees(Path.cwd())
        except Exception:
            worktrees = []

    print(format_list(filtered, by=args.by, worktrees=worktrees))
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    root = _require_initialized(_resolve_cli_root(args))
    exp = load_experiment(root, args.id)
    if args.json:
        print(json.dumps(exp, indent=2, ensure_ascii=False, default=str))
    else:
        print(_format_exp_show(exp))
    return 0


def _cmd_table(args: argparse.Namespace) -> int:
    root = _require_initialized(_resolve_cli_root(args))
    result = query_table(
        root,
        thread=args.thread,
        status=args.status,
        tier=args.tier,
        where=args.where,
        include_invalidated=args.include_invalidated,
        rows=args.rows,
        cols=args.cols,
        val=args.val,
        delta_vs=args.delta_vs,
        sort=args.sort,
        limit=args.limit,
    )
    print(format_table(result, fmt=args.format))
    if args.format == "csv" and result.get("warnings"):
        for w in result["warnings"]:
            print(f"Warning: {w}", file=sys.stderr)
    return 0


def _cmd_sql(args: argparse.Namespace) -> int:
    root = _require_initialized(_resolve_cli_root(args))
    columns, rows = query_sql(root, args.query)
    result = {
        "headers": columns,
        "rows": [list(r) for r in rows],
        "warnings": [],
        "meta": {"row_count": len(rows)},
    }
    print(format_table(result, fmt=args.format))
    return 0


def _cmd_review_context(args: argparse.Namespace) -> int:
    root = _require_initialized(_resolve_cli_root(args))
    print(build_review_context(root, args.id, cwd=Path.cwd()))
    return 0


def _cmd_ui(args: argparse.Namespace) -> int:
    root = _require_initialized(_resolve_cli_root(args))
    # Lazy import so the CLI remains usable without importing HTTP server modules.
    from research.server import serve_ui

    serve_ui(
        root,
        host=args.host,
        port=args.port,
        open_browser=not args.no_open,
    )
    return 0


def _cmd_pdf(args: argparse.Namespace) -> int:
    # Lazy import so normal `lab` commands remain instant and standalone.
    from research.pdf_watch import serve_pdf

    serve_pdf(
        Path(args.file),
        host=args.host,
        port=args.port,
        open_browser=not args.no_open,
        rex_forward=args.rex,
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    root_parent = argparse.ArgumentParser(add_help=False)
    root_parent.add_argument(
        "--root",
        default=argparse.SUPPRESS,
        metavar="PATH",
        help="Explicit research root directory (overrides RESEARCH_ROOT and auto-detection).",
    )

    parser = argparse.ArgumentParser(
        prog="lab",
        description="Minimalist zero-dependency research ledger, query/pivot engine, and offline viewer.",
    )
    parser.add_argument(
        "--root",
        default=None,
        metavar="PATH",
        help="Explicit research root directory (overrides RESEARCH_ROOT and auto-detection).",
    )

    subparsers = parser.add_subparsers(dest="subcommand", metavar="<subcommand>")

    # lab init
    p_init = subparsers.add_parser(
        "init",
        parents=[root_parent],
        help="Initialize a lab research root (shared across git worktrees by default).",
    )
    p_init.add_argument("--dir", default=None, metavar="PATH", help="Target directory for research root.")
    p_init.add_argument(
        "--no-git-link",
        action="store_true",
        help="Do not write <git-common-dir>/research.link when using --dir inside a git repo.",
    )
    p_init.set_defaults(func=_cmd_init)

    # lab env
    p_env = subparsers.add_parser(
        "env",
        parents=[root_parent],
        help="Show or configure host/cluster environment preconditions (~/.config/research/env.json).",
    )
    p_env.add_argument("--json", action="store_true", help="Output environment config as JSON.")
    env_sub = p_env.add_subparsers(dest="env_cmd", metavar="<action>")

    p_env_show = env_sub.add_parser("show", parents=[root_parent], help="Show environment capabilities.")
    p_env_show.add_argument("--json", action="store_true", help="Output environment config as JSON.")
    p_env_show.set_defaults(func=_cmd_env)

    p_env_set = env_sub.add_parser("set", parents=[root_parent], help="Configure an environment capability.")
    p_env_set.add_argument("capability", help="Capability name (e.g. compute, storage, telemetry).")
    p_env_set.add_argument("--status", default=None, help="Capability status (e.g. DRAFT, LOCKED).")
    p_env_set.add_argument("--skill", default=None, help="Bound skill name.")
    p_env_set.add_argument("--doc", default=None, help="Bound documentation path or URL.")
    p_env_set.add_argument("--notes", default=None, help="Additional notes.")
    p_env_set.add_argument("--cost-gate", dest="cost_gate", default=None, help="Cost confirmation threshold.")
    p_env_set.add_argument("--environment", default=None, help="Host/cluster environment name.")
    p_env_set.set_defaults(func=_cmd_env)
    p_env.set_defaults(func=_cmd_env)

    # lab decide
    p_decide = subparsers.add_parser(
        "decide",
        parents=[root_parent],
        help="Append a confirmed convention or decision to decisions.md.",
    )
    p_decide.add_argument("scope", help="Decision scope (e.g. eval, data, baseline, compute).")
    p_decide.add_argument("text", nargs="+", help="Decision text.")
    p_decide.add_argument(
        "--supersede",
        default="",
        metavar="MATCH",
        help="Tag active decisions in the same scope containing MATCH with [SUPERSEDED].",
    )
    p_decide.set_defaults(func=_cmd_decide)

    # lab brief
    p_brief = subparsers.add_parser(
        "brief",
        parents=[root_parent],
        help="Print a compact 0-context orientation brief.",
    )
    p_brief.add_argument("--thread", default="", help="Filter recent outcomes by research thread.")
    p_brief.add_argument("--max-recent", type=int, default=8, help="Max recent experiments to show (default: 8).")
    p_brief.set_defaults(func=_cmd_brief)

    # lab new
    p_new = subparsers.add_parser(
        "new",
        parents=[root_parent],
        help="Create a new experiment entry.",
    )
    p_new.add_argument("title", help="Short experiment title.")
    p_new.add_argument("--thread", default="", help="Research thread/topic.")
    p_new.add_argument("--parent", default="", help="Parent experiment ID.")
    p_new.add_argument("--status", default="idea", choices=VALID_STATUSES, help="Initial status (default: idea).")
    p_new.add_argument("--tier", default="", choices=VALID_TIERS, help="Experiment tier (probe, ablation, claim).")
    p_new.add_argument("--decision-rule", dest="decision_rule", default="", help="Hypothesis / decision rule.")
    p_new.add_argument("--cost", default="", help="Estimated or actual compute cost.")
    p_new.add_argument("--assumption", action="append", default=None, help="Assumption (repeatable).")
    p_new.add_argument("--command", default="", help="Launch command.")
    p_new.add_argument("--host", default="", help="Execution host override (defaults to local hostname).")
    p_new.add_argument("--job-id", dest="job_id", default="", help="Scheduler job ID.")
    p_new.add_argument("--telemetry-url", dest="telemetry_url", default="", help="External telemetry link.")
    p_new.add_argument("--output-dir", dest="output_dir", default="", metavar="PATH", help="External heavy output/checkpoint pointer (e.g. host:/ssd/...).")
    p_new.add_argument("--legacy-source", dest="legacy_source", default="", help="Legacy run path/URL for stubs.")
    p_new.add_argument("--tag", action="append", default=None, help="Tag (repeatable).")
    p_new.add_argument("--param", action="append", default=None, metavar="k=v", help="Parameter k=v (repeatable).")
    p_new.add_argument("--metric", action="append", default=None, metavar="k=v", help="Metric k=v (repeatable).")
    p_new.add_argument("--notes", default="", help="Initial notes.md content.")
    p_new.set_defaults(func=_cmd_new)

    # lab log
    p_log = subparsers.add_parser(
        "log",
        parents=[root_parent],
        help="Update metadata, params, metrics, live telemetry, or notes for an experiment.",
    )
    p_log.add_argument("id", help="Experiment ID (e.g. 1, exp-1, EXP-001).")
    p_log.add_argument("--status", default=None, choices=VALID_STATUSES, help="Updated status.")
    p_log.add_argument("--tier", default=None, choices=VALID_TIERS, help="Updated tier.")
    p_log.add_argument("--title", default=None, help="Updated title.")
    p_log.add_argument("--thread", default=None, help="Updated thread.")
    p_log.add_argument("--parent", default=None, help="Updated parent ID.")
    p_log.add_argument("--verdict", default=None, choices=VALID_VERDICTS, help="Outcome verdict.")
    p_log.add_argument("--takeaway", default=None, help="Concise takeaway.")
    p_log.add_argument("--decision-rule", dest="decision_rule", default=None, help="Updated decision rule.")
    p_log.add_argument("--cost", default=None, help="Updated cost.")
    p_log.add_argument("--command", default=None, help="Updated launch command.")
    p_log.add_argument("--host", default=None, help="Updated execution host.")
    p_log.add_argument("--job-id", dest="job_id", default=None, help="Updated job ID.")
    p_log.add_argument("--telemetry-url", dest="telemetry_url", default=None, help="Updated telemetry URL.")
    p_log.add_argument("--output-dir", dest="output_dir", default=None, metavar="PATH", help="Updated external output directory pointer.")
    p_log.add_argument("--param", action="append", default=None, metavar="k=v", help="Merge param k=v (repeatable).")
    p_log.add_argument("--metric", action="append", default=None, metavar="k=v", help="Merge metric k=v (repeatable).")
    p_log.add_argument("--live", action="append", default=None, metavar="k=v", help="Merge live k=v (repeatable).")
    p_log.add_argument("--params-file", dest="params_file", default=None, metavar="FILE", help="Merge params from JSON file.")
    p_log.add_argument("--metrics-file", dest="metrics_file", default=None, metavar="FILE", help="Merge metrics from JSON file.")
    p_log.add_argument("--live-file", dest="live_file", default=None, metavar="FILE", help="Merge live metrics from JSON file.")
    p_log.add_argument("--notes", default=None, help="Write notes.md text.")
    p_log.add_argument("--append-notes", dest="append_notes", action="store_true", help="Append to notes.md instead of replacing.")
    p_log.add_argument("--capture-patch", dest="capture_patch", action="store_true", help="Save `git diff HEAD` to git.patch.")
    p_log.set_defaults(func=_cmd_log)

    # lab invalidate
    p_inv = subparsers.add_parser(
        "invalidate",
        parents=[root_parent],
        help="Mark an experiment as invalidated with a reason.",
    )
    p_inv.add_argument("id", help="Experiment ID to invalidate.")
    p_inv.add_argument("--reason", required=True, help="Why the experiment is invalid.")
    p_inv.add_argument("--superseded-by", dest="superseded_by", default="", help="Replacement experiment ID.")
    p_inv.set_defaults(func=_cmd_invalidate)

    # lab ls
    p_ls = subparsers.add_parser(
        "ls",
        parents=[root_parent],
        help="List experiments by date, topic/thread, id, lineage tree, or git worktrees.",
    )
    p_ls.add_argument(
        "--by",
        default="date",
        choices=("date", "topic", "thread", "id", "tree", "worktrees"),
        help="Grouping/view mode (default: date).",
    )
    p_ls.add_argument("--thread", default=None, help="Filter by thread.")
    p_ls.add_argument("--status", default=None, help="Filter by status (comma-separated).")
    p_ls.add_argument(
        "--include-invalidated",
        dest="include_invalidated",
        action="store_true",
        help="Include invalidated experiments.",
    )
    p_ls.set_defaults(func=_cmd_ls)

    # lab show
    p_show = subparsers.add_parser(
        "show",
        parents=[root_parent],
        help="Display full metadata and metrics for an experiment.",
    )
    p_show.add_argument("id", help="Experiment ID.")
    p_show.add_argument("--json", action="store_true", help="Output raw hydrated JSON.")
    p_show.set_defaults(func=_cmd_show)

    # lab table
    p_table = subparsers.add_parser(
        "table",
        parents=[root_parent],
        help="Query experiments into a flat table or Excel-style pivot/aggregation table.",
    )
    p_table.add_argument("--thread", default=None, help="Filter by thread.")
    p_table.add_argument("--status", default=None, help="Filter by status (comma-separated).")
    p_table.add_argument("--tier", default=None, help="Filter by tier (comma-separated).")
    p_table.add_argument("--where", action="append", default=None, metavar="EXPR", help="Filter expression (e.g. lr=1e-4, acc>0.8).")
    p_table.add_argument("--include-invalidated", dest="include_invalidated", action="store_true", help="Include invalidated runs.")
    p_table.add_argument("--rows", default=None, help="Pivot row grouping field(s), comma-separated.")
    p_table.add_argument("--cols", default=None, help="Flat columns or pivot column field(s), comma-separated.")
    p_table.add_argument("--val", default=None, help="Pivot metric:agg spec (e.g. acc:mean_std).")
    p_table.add_argument("--delta-vs", dest="delta_vs", default=None, metavar="k=v", help="Baseline row selector for delta columns.")
    p_table.add_argument("--sort", default=None, help="Sort column (prefix '-' for descending).")
    p_table.add_argument("--limit", type=int, default=None, help="Limit number of output rows.")
    p_table.add_argument(
        "--format",
        default="md",
        choices=("md", "csv", "latex", "json"),
        help="Output format (default: md).",
    )
    p_table.set_defaults(func=_cmd_table)

    # lab sql
    p_sql = subparsers.add_parser(
        "sql",
        parents=[root_parent],
        help="Run a read-only SQL query against the disposable local SQLite index.",
    )
    p_sql.add_argument("query", help="SQL query (tables: runs, experiments, kv, _meta).")
    p_sql.add_argument(
        "--format",
        default="md",
        choices=("md", "csv", "json", "latex"),
        help="Output format (default: md).",
    )
    p_sql.set_defaults(func=_cmd_sql)

    # lab review-context
    p_rev = subparsers.add_parser(
        "review-context",
        parents=[root_parent],
        help="Build a cold-start review packet for an experiment.",
    )
    p_rev.add_argument("id", help="Experiment ID.")
    p_rev.set_defaults(func=_cmd_review_context)

    # lab ui
    p_ui = subparsers.add_parser(
        "ui",
        parents=[root_parent],
        help="Launch the offline read-only web viewer.",
    )
    p_ui.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    p_ui.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765).")
    p_ui.add_argument("--no-open", dest="no_open", action="store_true", help="Do not open a web browser automatically.")
    p_ui.set_defaults(func=_cmd_ui)

    # lab pdf
    p_pdf = subparsers.add_parser(
        "pdf",
        help="Watch a single PDF file with LaTeX-safe live reload (standalone, no lab init required).",
    )
    p_pdf.add_argument("file", help="Path to the PDF file to watch (need not exist yet).")
    p_pdf.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    p_pdf.add_argument("--port", type=int, default=8777, help="Bind port (default: 8777).")
    p_pdf.add_argument("--no-open", dest="no_open", action="store_true", help="Do not open a web browser automatically.")
    p_pdf.add_argument("--rex", action="store_true", help="Force 'rex forward open <port>' (auto-detected inside Rex unless --no-open).")
    p_pdf.set_defaults(func=_cmd_pdf)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(_normalize_argv(raw_argv))

    if not getattr(args, "subcommand", None):
        parser.print_help()
        return 0

    try:
        return int(args.func(args))
    except (FileNotFoundError, ValueError, sqlite3.Error, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
