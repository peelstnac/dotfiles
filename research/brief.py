"""0-context orientation (`build_brief`) and cold-start review context (`build_review_context`)."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
from typing import Any

from research.store import (
    VALID_STATUSES,
    find_git_info,
    flatten_dict,
    is_initialized,
    list_experiments,
    list_git_worktrees,
    load_env_config,
    load_experiment,
)

_EXP_NUM_RE = re.compile(r"(?i)^EXP-(\d+)$")
_DIFF_GIT_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")
_DIFF_PLUS_RE = re.compile(r"^\+\+\+ b/(.+)$")
_SENSITIVE_PATH_RE = re.compile(
    r"(?i)(?:^|[/_.-])("
    r"eval|evals|evaluate|evaluation|metric|metrics|score|scorer|scoring|"
    r"bench|benchmark|benchmarks|grader|judge|rubric|"
    r"data|dataset|datasets|dataloader|split|splits|"
    r"testset|test_set|val|valid|validation|"
    r"baseline|baselines|prompt|prompts|preprocess"
    r")(?:[/_.-]|$)"
)

_DECISIONS_BOILERPLATE = (
    "Record confirmed conventions with",
    "Mark obsolete entries with",
)

_CAPABILITY_ORDER = ("compute", "storage", "telemetry")


def _truncate_text(text: str, *, max_lines: int, max_chars: int, label: str) -> str:
    cleaned = text.strip()
    if not cleaned:
        return ""
    lines = cleaned.splitlines()
    truncated = False
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        truncated = True
    joined = "\n".join(lines)
    if len(joined) > max_chars:
        joined = joined[:max_chars].rstrip()
        truncated = True
    if truncated:
        return f"{joined}\n\n_(truncated — see {label})_"
    return joined


def _read_charter(root: Path, *, max_lines: int, max_chars: int) -> str:
    charter_path = Path(root) / "charter.md"
    if not charter_path.is_file():
        return "_(no charter.md yet)_"
    try:
        raw = charter_path.read_text(encoding="utf-8")
    except OSError:
        return "_(unable to read charter.md)_"

    lines = raw.strip().splitlines()
    if lines and lines[0].strip().startswith("# "):
        lines = lines[1:]
    body = "\n".join(lines).strip()
    if not body:
        return "_(charter.md is empty)_"
    return _truncate_text(body, max_lines=max_lines, max_chars=max_chars, label="charter.md")


def _parse_decisions(root: Path) -> tuple[list[str], int]:
    """Return `(active_decision_lines, superseded_count)` from `decisions.md`."""
    decisions_path = Path(root) / "decisions.md"
    if not decisions_path.is_file():
        return [], 0
    try:
        raw = decisions_path.read_text(encoding="utf-8")
    except OSError:
        return [], 0

    active: list[str] = []
    superseded = 0
    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if any(line.startswith(prefix) for prefix in _DECISIONS_BOILERPLATE):
            continue
        if "[superseded]" in line.lower():
            superseded += 1
            continue
        active.append(line)
    return active, superseded


def _format_scalar(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, float):
        return f"{val:.4g}"
    if isinstance(val, (list, dict)):
        raw = json.dumps(val, ensure_ascii=False)
        return raw if len(raw) <= 36 else raw[:33] + "..."
    text = str(val)
    return text if len(text) <= 40 else text[:37] + "..."


def _format_compact_kv(data: dict[str, Any], limit: int = 3) -> str:
    flat = flatten_dict(data)
    if not flat:
        return ""
    items = list(flat.items())
    parts = [f"{k}={_format_scalar(v)}" for k, v in items[:limit]]
    if len(items) > limit:
        parts.append(f"+{len(items) - limit}")
    return ", ".join(parts)


def _numeric_exp_id(exp_id: str) -> int:
    match = _EXP_NUM_RE.fullmatch(str(exp_id))
    return int(match.group(1)) if match else -1


def _recency_key(exp: dict[str, Any]) -> tuple[str, int, str]:
    ts = str(exp.get("updated_at") or exp.get("created_at") or "")
    exp_id = str(exp.get("id", ""))
    return (ts, _numeric_exp_id(exp_id), exp_id)


def _format_env_section() -> list[str]:
    env_path, env_data = load_env_config()
    env_name = str(env_data.get("environment") or "").strip()
    caps = env_data.get("capabilities")
    if not isinstance(caps, dict):
        caps = {}

    header_line = f"- **Env config:** `{env_path}`"
    if env_name:
        header_line += f" (`{env_name}`)"
    lines = [header_line]

    if not caps:
        lines.append(
            "- **Capabilities:** _(none bound — run `lab env set <cap> ...` or `research-init`)_"
        )
        return lines

    ordered_keys = [k for k in _CAPABILITY_ORDER if k in caps] + sorted(
        k for k in caps if k not in _CAPABILITY_ORDER
    )
    for cap_name in ordered_keys:
        entry = caps.get(cap_name)
        if not isinstance(entry, dict):
            continue
        status = str(entry.get("status") or "").strip()
        badge = f" [{status}]" if status else ""
        details: list[str] = []
        if entry.get("skill"):
            details.append(f"skill=`{entry['skill']}`")
        if entry.get("doc"):
            details.append(f"doc=`{entry['doc']}`")
        if entry.get("cost_gate"):
            details.append(f"cost_gate=`{entry['cost_gate']}`")
        if entry.get("notes"):
            note = str(entry["notes"]).strip().replace("\n", " ")
            if len(note) > 80:
                note = note[:77] + "..."
            details.append(note)
        detail_str = " | ".join(details) if details else "_(no details)_"
        lines.append(f"- **{cap_name}**{badge}: {detail_str}")
    return lines


def _canonical_path(raw: str) -> str:
    if not raw:
        return ""
    try:
        return str(Path(raw).resolve())
    except OSError:
        return raw


def _compact_timestamp(ts: str) -> str:
    cleaned = str(ts).strip()
    if len(cleaned) >= 16 and cleaned[10] in ("T", " "):
        suffix = "Z" if cleaned.endswith("Z") else ""
        return f"{cleaned[:10]} {cleaned[11:16]}{suffix}"
    return cleaned


def _format_exp_oneliner(exp: dict[str, Any]) -> str:
    exp_id = exp["id"]
    status = exp.get("status", "idea")
    tier = exp.get("tier", "")
    verdict = exp.get("verdict", "")
    thread = exp.get("thread", "")
    title = exp.get("title", "")

    badges = [status]
    if tier:
        badges.append(tier)
    if verdict:
        badges.append(verdict)
    badge_str = "|".join(badges)

    id_fmt = f"~~**{exp_id}**~~" if status == "invalidated" else f"**{exp_id}**"
    thread_str = f" ({thread})" if thread else ""

    run_context_bits: list[str] = []
    if status == "running":
        host = str(exp.get("host") or "").strip()
        if host:
            run_context_bits.append(f"@{host}")
        updated = _compact_timestamp(exp.get("updated_at") or exp.get("created_at") or "")
        if updated:
            run_context_bits.append(f"(updated {updated})")
    run_context_str = f" {' '.join(run_context_bits)}" if run_context_bits else ""

    extras: list[str] = []
    metric_summary = _format_compact_kv(exp.get("metrics") or {}, limit=3)
    if metric_summary:
        extras.append(metric_summary)
    elif exp.get("live"):
        live_summary = _format_compact_kv(exp.get("live") or {}, limit=3)
        if live_summary:
            extras.append(f"live: {live_summary}")

    if status == "invalidated":
        reason = exp.get("invalidated_reason", "").strip()
        sup = exp.get("superseded_by", "").strip()
        inv_note = f"invalidated: {reason}" if reason else "invalidated"
        if sup:
            inv_note += f" -> {sup}"
        extras.append(inv_note)
    elif exp.get("takeaway"):
        takeaway = str(exp["takeaway"]).strip().replace("\n", " ")
        if len(takeaway) > 100:
            takeaway = takeaway[:97] + "..."
        extras.append(takeaway)

    suffix = f" — {' | '.join(extras)}" if extras else ""
    return f"- {id_fmt} [{badge_str}]{thread_str} {title}{run_context_str}{suffix}"


def build_brief(
    root: Path,
    *,
    thread: str = "",
    cwd: Path | None = None,
    max_recent: int = 8,
) -> str:
    """Build a compact ~1-page 0-context Markdown orientation brief."""
    root_path = Path(root).resolve()
    initialized = is_initialized(root_path)
    clean_thread = thread.strip() if thread else ""

    sections: list[str] = ["# Research Brief"]

    # 1) Project root & Environment bindings
    init_note = "" if initialized else " _(not initialized — run `lab init`)_"
    meta_lines = [f"- **Root:** `{root_path}`{init_note}"]
    if clean_thread:
        meta_lines.append(f"- **Thread filter:** `{clean_thread}`")
    meta_lines.extend(_format_env_section())
    sections.append("\n".join(meta_lines))

    # 2) Charter summary
    charter_summary = _read_charter(root_path, max_lines=16, max_chars=1000)
    sections.append(f"## Charter\n{charter_summary}")

    # 3) Active decisions
    active_decisions, superseded_count = _parse_decisions(root_path)
    dec_lines: list[str] = ["## Active Decisions"]
    if active_decisions:
        max_decisions = 15
        shown = active_decisions[-max_decisions:]
        if len(active_decisions) > max_decisions:
            dec_lines.append(
                f"_(showing latest {max_decisions} of {len(active_decisions)} active decisions — see decisions.md)_"
            )
        for item in shown:
            dec_lines.append(item if item.startswith(("-", "*")) else f"- {item}")
    else:
        dec_lines.append("- _(none recorded yet — use `lab decide <scope> \"<text>\"`)_")
    if superseded_count > 0:
        noun = "decision" if superseded_count == 1 else "decisions"
        dec_lines.append(f"_{superseded_count} superseded {noun} omitted — see decisions.md_")
    sections.append("\n".join(dec_lines))

    # 4) Active Frontier & Worktrees
    all_exps = list_experiments(root_path) if initialized else []
    scoped_exps = (
        [e for e in all_exps if e.get("thread") == clean_thread] if clean_thread else all_exps
    )
    active_scoped = [e for e in scoped_exps if e.get("status") in ("running", "planned")]

    worktrees = list_git_worktrees(cwd)
    git_info = find_git_info(cwd)
    current_wt = _canonical_path(git_info["toplevel"] or "") if git_info["in_git"] else ""

    exps_by_wt: dict[str, list[dict[str, Any]]] = {}
    for exp in all_exps:
        wt_key = _canonical_path(exp.get("worktree", ""))
        if wt_key:
            exps_by_wt.setdefault(wt_key, []).append(exp)

    frontier_lines: list[str] = ["## Active Frontier & Worktrees"]
    if worktrees:
        highlighted: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        quiet_count = 0
        prunable_quiet_count = 0
        for wt in worktrees:
            wt_key = _canonical_path(wt["path"])
            wt_exps = exps_by_wt.get(wt_key, [])
            wt_active = [e for e in wt_exps if e.get("status") in ("running", "planned")]
            is_current = bool(current_wt and wt_key == current_wt)
            if wt.get("is_main") or is_current or wt_active:
                highlighted.append((wt, wt_active))
            else:
                quiet_count += 1
                if wt.get("prunable"):
                    prunable_quiet_count += 1

        for wt, wt_active in highlighted:
            wt_key = _canonical_path(wt["path"])
            tags: list[str] = []
            if wt.get("is_main"):
                tags.append("main")
            if current_wt and wt_key == current_wt:
                tags.append("current")
            if wt_active:
                tags.append("active")
            if wt.get("prunable"):
                tags.append("prunable")
            tag_str = f"[{', '.join(tags)}]" if tags else ""
            branch_str = wt.get("branch") or ("(bare)" if wt.get("bare") else "(detached)")
            run_desc = ""
            if wt_active:
                run_bits = [f"{e['id']} ({e['status']}: {e['title']})" for e in wt_active[:4]]
                if len(wt_active) > 4:
                    run_bits.append(f"+{len(wt_active) - 4} more")
                run_desc = " — " + "; ".join(run_bits)
            else:
                total_here = len(exps_by_wt.get(wt_key, []))
                if total_here:
                    run_desc = f" — {total_here} historical run(s)"
            frontier_lines.append(
                f"- {tag_str} `{wt['path']}` (`{branch_str}`){run_desc}"
            )

        if quiet_count > 0:
            noun = "worktree" if quiet_count == 1 else "worktrees"
            prunable_note = f" ({prunable_quiet_count} prunable)" if prunable_quiet_count > 0 else ""
            frontier_lines.append(
                f"- _{quiet_count} quiet/historical {noun}{prunable_note} — run `lab ls --by worktrees`_"
            )

    if active_scoped:
        if worktrees:
            frontier_lines.append("")
        frontier_lines.append("**Active runs (`running`/`planned`):**")
        for exp in sorted(active_scoped, key=_recency_key, reverse=True):
            line = _format_exp_oneliner(exp)
            if exp.get("job_id"):
                line += f" (job `{exp['job_id']}`)"
            if exp.get("output_dir"):
                line += f" [out: `{exp['output_dir']}`]"
            frontier_lines.append(line)
    elif not worktrees:
        frontier_lines.append("- _(no active running or planned experiments)_")

    sections.append("\n".join(frontier_lines))

    # 5) Recent Outcomes & Invalidations
    heading = (
        f"## Recent Outcomes & Invalidations (thread: {clean_thread})"
        if clean_thread
        else "## Recent Outcomes & Invalidations"
    )
    recent_lines: list[str] = [heading]

    if not scoped_exps:
        recent_lines.append("- _(no experiments recorded yet)_")
    else:
        counts: dict[str, int] = {}
        for exp in scoped_exps:
            st = str(exp.get("status") or "idea")
            counts[st] = counts.get(st, 0) + 1
        ordered_statuses = [s for s in VALID_STATUSES if s in counts] + sorted(
            s for s in counts if s not in VALID_STATUSES
        )
        breakdown = ", ".join(f"{counts[s]} {s}" for s in ordered_statuses)
        recent_lines.append(f"_Total: {len(scoped_exps)} runs ({breakdown})_")

        limit = max(0, int(max_recent))
        recent = sorted(scoped_exps, key=_recency_key, reverse=True)[:limit]
        for exp in recent:
            recent_lines.append(_format_exp_oneliner(exp))

    sections.append("\n".join(recent_lines))
    return "\n\n".join(sections) + "\n"


def _extract_diff_files(diff_text: str) -> list[str]:
    files: list[str] = []
    seen: set[str] = set()
    for line in diff_text.splitlines():
        m_git = _DIFF_GIT_RE.match(line)
        if m_git:
            path = m_git.group(2).strip()
            if path and path != "/dev/null" and path not in seen:
                seen.add(path)
                files.append(path)
            continue
        m_plus = _DIFF_PLUS_RE.match(line)
        if m_plus:
            path = m_plus.group(1).strip()
            if path and path != "/dev/null" and path not in seen:
                seen.add(path)
                files.append(path)
    return files


def _load_review_diff(exp: dict[str, Any], cwd: Path | None) -> tuple[str, str]:
    """Return `(source_label, diff_text)` from stored `git.patch` or live `git diff HEAD`."""
    exp_dir = Path(exp["dir"])
    patch_file = exp_dir / "git.patch"
    if patch_file.is_file():
        try:
            patch_text = patch_file.read_text(encoding="utf-8")
        except OSError:
            patch_text = ""
        if patch_text.strip():
            return "git.patch", patch_text

    git_cwd: Path | None = None
    if cwd is not None:
        git_cwd = Path(cwd).expanduser().resolve()
    elif exp.get("worktree") and Path(str(exp["worktree"])).is_dir():
        git_cwd = Path(str(exp["worktree"])).resolve()
    else:
        git_cwd = Path.cwd().resolve()

    git_info = find_git_info(git_cwd)
    if not git_info["in_git"] or not git_info["toplevel"]:
        return "", ""

    repo_dir = Path(git_info["toplevel"])
    try:
        res = subprocess.run(
            ["git", "diff", "HEAD"],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            res = subprocess.run(
                ["git", "diff"],
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                check=False,
            )
        if res.returncode == 0 and res.stdout.strip():
            return "live git diff HEAD", res.stdout
    except (OSError, subprocess.SubprocessError):
        pass
    return "", ""


def _format_kv_block(data: dict[str, Any]) -> str:
    flat = flatten_dict(data)
    if not flat:
        return "_(none)_"
    return "\n".join(f"- `{k}`: `{json.dumps(v, ensure_ascii=False)}`" for k, v in sorted(flat.items()))


def _diff_flat_dicts(parent_d: dict[str, Any], child_d: dict[str, Any]) -> list[str]:
    p_flat = flatten_dict(parent_d)
    c_flat = flatten_dict(child_d)
    changes: list[str] = []
    for key in sorted(set(p_flat) | set(c_flat)):
        in_p = key in p_flat
        in_c = key in c_flat
        if in_p and in_c:
            if p_flat[key] != c_flat[key]:
                changes.append(
                    f"- `{key}`: `{json.dumps(p_flat[key], ensure_ascii=False)}` -> `{json.dumps(c_flat[key], ensure_ascii=False)}`"
                )
        elif in_c:
            changes.append(f"- `{key}`: _(added)_ `{json.dumps(c_flat[key], ensure_ascii=False)}`")
        else:
            changes.append(f"- `{key}`: `{json.dumps(p_flat[key], ensure_ascii=False)}` -> _(removed)_")
    return changes


def build_review_context(root: Path, exp_id: str, *, cwd: Path | None = None) -> str:
    """Assemble a clean cold-start review packet for a target experiment."""
    root_path = Path(root).resolve()
    exp = load_experiment(root_path, exp_id)
    exp_dir = Path(exp["dir"])

    sections: list[str] = [
        f"# Cold-Start Review Context: {exp['id']} — {exp['title']}\n\n"
        "_Review focus: check for confounders, silent assumptions, evaluation/baseline fairness, "
        "and alignment with the charter and confirmed decisions._"
    ]

    # 1) Charter
    charter_text = _read_charter(root_path, max_lines=60, max_chars=3500)
    sections.append(f"## Charter\n{charter_text}")

    # 2) Active Decisions
    active_decisions, superseded_count = _parse_decisions(root_path)
    dec_lines = ["## Active Decisions"]
    if active_decisions:
        for item in active_decisions:
            dec_lines.append(item if item.startswith(("-", "*")) else f"- {item}")
    else:
        dec_lines.append("- _(none recorded)_")
    if superseded_count > 0:
        noun = "decision" if superseded_count == 1 else "decisions"
        dec_lines.append(f"_{superseded_count} superseded {noun} omitted — see decisions.md_")
    sections.append("\n".join(dec_lines))

    # 3) Target Experiment Full Metadata, Params, Metrics, Assumptions, Notes
    meta_lines = [f"## Target Experiment: {exp['id']}"]
    meta_pairs = [
        ("Title", exp.get("title")),
        ("Status", exp.get("status")),
        ("Tier", exp.get("tier")),
        ("Thread", exp.get("thread")),
        ("Parent", exp.get("parent")),
        ("Verdict", exp.get("verdict")),
        ("Decision Rule", exp.get("decision_rule")),
        ("Cost", exp.get("cost")),
        ("Takeaway", exp.get("takeaway")),
        ("Invalidated Reason", exp.get("invalidated_reason")),
        ("Superseded By", exp.get("superseded_by")),
        ("Command", f"`{exp['command']}`" if exp.get("command") else ""),
        ("Host", exp.get("host")),
        ("Output Dir", f"`{exp['output_dir']}`" if exp.get("output_dir") else ""),
        ("Job ID", exp.get("job_id")),
        ("Telemetry URL", exp.get("telemetry_url")),
        ("Legacy Source", exp.get("legacy_source")),
        ("Worktree", f"`{exp['worktree']}`" if exp.get("worktree") else ""),
        ("Branch", f"`{exp['branch']}`" if exp.get("branch") else ""),
        (
            "Git SHA",
            f"`{exp['git_sha']}`{' (dirty)' if exp.get('git_dirty') else ''}"
            if exp.get("git_sha")
            else ("(dirty)" if exp.get("git_dirty") else ""),
        ),
        ("Tags", ", ".join(exp.get("tags") or [])),
        ("Created", exp.get("created_at")),
        ("Updated", exp.get("updated_at")),
    ]
    for label, val in meta_pairs:
        if val:
            meta_lines.append(f"- **{label}:** {val}")

    assumptions = exp.get("assumptions") or []
    meta_lines.append("\n### Assumptions")
    if assumptions:
        for item in assumptions:
            meta_lines.append(f"- {item}")
    else:
        meta_lines.append("- _(none explicitly stated — inspect for silent assumptions)_")

    meta_lines.append("\n### Params")
    meta_lines.append(_format_kv_block(exp.get("params") or {}))

    meta_lines.append("\n### Metrics")
    meta_lines.append(_format_kv_block(exp.get("metrics") or {}))

    if exp.get("live"):
        meta_lines.append("\n### Live Telemetry")
        meta_lines.append(_format_kv_block(exp.get("live") or {}))

    companions: list[str] = []
    if exp.get("has_curves"):
        companions.append("curves.jsonl")
    if exp.get("has_samples"):
        companions.append("samples.jsonl")
    if exp.get("has_table"):
        companions.append("table.csv")
    if exp.get("has_patch"):
        companions.append("git.patch")
    if exp.get("artifacts"):
        companions.append(f"artifacts ({len(exp['artifacts'])}: {', '.join(exp['artifacts'][:6])})")
    if companions:
        meta_lines.append(f"\n### Companion Files\n- {', '.join(companions)}")

    notes_path = exp_dir / "notes.md"
    if notes_path.is_file():
        try:
            notes_raw = notes_path.read_text(encoding="utf-8").strip()
        except OSError:
            notes_raw = ""
        if notes_raw:
            notes_trimmed = _truncate_text(notes_raw, max_lines=120, max_chars=6000, label="notes.md")
            meta_lines.append(f"\n### Notes\n{notes_trimmed}")

    sections.append("\n".join(meta_lines))

    # 4) Parent Experiment Summary
    parent_id = str(exp.get("parent") or "").strip()
    if parent_id:
        parent_lines = [f"## Parent Experiment: {parent_id}"]
        try:
            parent_exp = load_experiment(root_path, parent_id)
            parent_lines.append(_format_exp_oneliner(parent_exp))
            if parent_exp.get("status") == "invalidated":
                parent_lines.append(
                    f"> **WARNING:** Parent `{parent_exp['id']}` was INVALIDATED "
                    f"({parent_exp.get('invalidated_reason') or 'no reason recorded'})."
                )
            elif parent_exp.get("status") == "failed":
                parent_lines.append(
                    f"> **NOTE:** Parent `{parent_exp['id']}` has status `failed`."
                )
            if parent_exp.get("decision_rule"):
                parent_lines.append(f"- **Decision Rule:** {parent_exp['decision_rule']}")
            if parent_exp.get("params"):
                parent_lines.append("- **Parent Params:** " + _format_compact_kv(parent_exp["params"], limit=8))
            if parent_exp.get("metrics"):
                parent_lines.append("- **Parent Metrics:** " + _format_compact_kv(parent_exp["metrics"], limit=8))

            param_diff = _diff_flat_dicts(parent_exp.get("params") or {}, exp.get("params") or {})
            if param_diff:
                parent_lines.append("\n### Param Changes vs Parent")
                parent_lines.extend(param_diff)
        except FileNotFoundError:
            parent_lines.append(f"- _(parent experiment `{parent_id}` not found in ledger)_")
        sections.append("\n".join(parent_lines))

    # 5) Thread History (including past failed & invalidated runs)
    thread_name = str(exp.get("thread") or "").strip()
    if thread_name:
        peers = [
            e
            for e in list_experiments(root_path)
            if e.get("thread") == thread_name and e.get("id") != exp["id"]
        ]
        thread_lines = [f"## Thread History: {thread_name}"]
        if not peers:
            thread_lines.append("- _(no other experiments in this thread yet)_")
        else:
            flagged = [e for e in peers if e.get("status") in ("failed", "invalidated")]
            if flagged:
                thread_lines.append(
                    f"_Includes {len(flagged)} past `failed`/`invalidated` run(s) — check for repeated pitfalls._"
                )
            for peer in peers:
                thread_lines.append(_format_exp_oneliner(peer))
        sections.append("\n".join(thread_lines))

    # 6) Git Diff & Sensitive Measurement/Eval/Data File Check
    diff_source, diff_text = _load_review_diff(exp, cwd)
    diff_lines = ["## Code Diff & Measurement Audit"]
    if not diff_text:
        diff_lines.append("- _(no stored `git.patch` or uncommitted git diff found)_")
    else:
        touched_files = _extract_diff_files(diff_text)
        sensitive_files = [p for p in touched_files if _SENSITIVE_PATH_RE.search(p)]

        diff_lines.append(f"- **Source:** {diff_source}")
        if touched_files:
            diff_lines.append(f"- **Modified files ({len(touched_files)}):** " + ", ".join(f"`{p}`" for p in touched_files))

        if sensitive_files:
            diff_lines.append("")
            diff_lines.append("> **WARNING — Eval / Metric / Data Files Touched:**")
            for path in sensitive_files:
                diff_lines.append(f"> - `{path}`")

        trimmed_diff = _truncate_text(diff_text, max_lines=240, max_chars=16000, label=diff_source)
        diff_lines.append("")
        diff_lines.append("```diff")
        diff_lines.append(trimmed_diff)
        diff_lines.append("```")

    sections.append("\n".join(diff_lines))
    return "\n\n".join(sections) + "\n"
