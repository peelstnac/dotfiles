"""Unified command-line interface for multi-CLI `swarm`."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import sys
import time
from typing import Any, Sequence

from swarm_cli import backends, board, config, git_ops, runner

_RESERVED_NAMES = frozenset({"all", "system", "user", "orchestrator", "coordinator"})


def _err(msg: str) -> None:
    print(f"swarm: {msg}", file=sys.stderr)


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _is_run_active(meta: dict[str, Any]) -> bool:
    status = str(meta.get("status", ""))
    if status not in ("starting", "running"):
        return False
    rpid = meta.get("runner_pid")
    return True if status == "starting" and not rpid else _pid_alive(rpid)


def _new_run_id() -> str:
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"


def _list_runs(state_root: Path) -> list[tuple[Path, dict[str, Any]]]:
    if not state_root.is_dir():
        return []
    runs: list[tuple[Path, dict[str, Any]]] = []
    for child in state_root.iterdir():
        meta_path = child / "meta.json"
        if not meta_path.is_file():
            continue
        try:
            meta = board.load_meta(child)
            runs.append((child, meta))
        except (OSError, ValueError):
            continue
    runs.sort(key=lambda item: (str(item[1].get("created_at", "")), item[0].name), reverse=True)
    return runs


def _resolve_run_dir(run_id: str | None = None, *, allow_inactive: bool = False) -> Path:
    root = git_ops.swarm_state_root()
    if run_id:
        candidate = root / run_id
        if (candidate / "meta.json").is_file():
            return candidate
        direct = Path(run_id)
        if (direct / "meta.json").is_file():
            return direct
        raise FileNotFoundError(f"Run not found: {run_id}")

    env_dir = os.environ.get("SWARM_DIR", "").strip()
    if env_dir:
        cand = Path(env_dir)
        if (cand / "meta.json").is_file():
            return cand

    env_id = os.environ.get("SWARM_RUN_ID", "").strip()
    if env_id:
        cand = root / env_id
        if (cand / "meta.json").is_file():
            return cand

    runs = _list_runs(root)
    for rdir, meta in runs:
        if _is_run_active(meta):
            return rdir
    if allow_inactive and runs:
        return runs[0][0]
    raise FileNotFoundError("No active swarm run found (specify run ID or set SWARM_DIR).")


def _default_sender(meta: dict[str, Any], explicit: str | None) -> str:
    if explicit:
        return explicit.strip()
    env_agent = os.environ.get("SWARM_AGENT", "").strip()
    if env_agent:
        return env_agent
    return "coordinator" if meta.get("mode") == "2-tier" else "user"


def _read_brief(brief_opt: str | None, extra_parts: Sequence[str]) -> str:
    if brief_opt == "-":
        return sys.stdin.read().strip()
    if brief_opt:
        path = Path(brief_opt)
        if not path.is_file():
            raise FileNotFoundError(f"Brief file not found: {path}")
        return path.read_text(encoding="utf-8").strip()
    if extra_parts:
        if list(extra_parts) == ["-"]:
            return sys.stdin.read().strip()
        return " ".join(extra_parts).strip()
    if not sys.stdin.isatty():
        return sys.stdin.read().strip()
    return ""


def _stop_runner_processes(meta: dict[str, Any], *, grace: float = 2.0) -> None:
    my_pid = os.getpid()
    try:
        my_pgid = os.getpgid(0)
    except OSError:
        my_pgid = my_pid

    pgid = meta.get("runner_pgid")
    rpid = meta.get("runner_pid")
    pids = [p for p in [rpid, *(a.get("pid") for a in meta.get("agents", {}).values())] if p and p != my_pid]

    if pgid and pgid != my_pgid:
        try:
            os.killpg(int(pgid), signal.SIGTERM)
        except OSError:
            pass
    else:
        for pid in pids:
            try:
                os.kill(int(pid), signal.SIGTERM)
            except OSError:
                pass

    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if not any(_pid_alive(p) for p in pids):
            return
        time.sleep(0.05)

    if pgid and pgid != my_pgid:
        try:
            os.killpg(int(pgid), signal.SIGKILL)
        except OSError:
            pass
    for pid in pids:
        if _pid_alive(pid):
            try:
                os.kill(int(pid), signal.SIGKILL)
            except OSError:
                pass
    kill_deadline = time.monotonic() + 1.0
    while time.monotonic() < kill_deadline:
        if not any(_pid_alive(p) for p in pids):
            break
        time.sleep(0.05)


def _init_run_storage(
    *,
    mode: str,
    lead_name: str,
    external_lead: bool,
    backend_name: str,
    model: str,
    worker_backend: str | None = None,
    worker_model: str | None = None,
    max_turns: int,
    brief_text: str = "",
) -> tuple[str, Path, dict[str, Any]]:
    backend_norm = backends.validate_backend(backend_name)
    worker_backend_norm = backends.validate_backend(worker_backend if worker_backend is not None else backend_norm)
    worker_model_val = model if worker_model is None else worker_model
    if max_turns < 1:
        raise ValueError("--max-turns must be >= 1")

    cwd = Path.cwd().resolve()
    repo_root = git_ops.git_toplevel(cwd)
    state_root = git_ops.swarm_state_root(cwd)
    run_id = _new_run_id()
    run_dir = state_root / run_id
    for sub in ("cursors", "artifacts", "logs"):
        (run_dir / sub).mkdir(parents=True, exist_ok=True)

    branch = ""
    base_sha = ""
    snapshotted = False
    if repo_root is not None:
        branch, base_sha, snapshotted = git_ops.snapshot_branch(repo_root, run_id)
        lead_wt = str(git_ops.create_worktree(repo_root, git_ops.agent_worktree_path(run_id, lead_name), branch))
    else:
        lead_wt = str(cwd)

    if brief_text:
        board.atomic_write_text(run_dir / "brief.md", brief_text + "\n")

    now = board.utc_now()
    meta: dict[str, Any] = {
        "id": run_id,
        "mode": mode,
        "status": "starting",
        "created_at": now,
        "updated_at": now,
        "repo_root": str(repo_root) if repo_root else "",
        "branch": branch,
        "base_sha": base_sha,
        "snapshotted": snapshotted,
        "default_backend": backend_norm,
        "default_model": model,
        "worker_backend": worker_backend_norm,
        "worker_model": worker_model_val,
        "max_turns": max_turns,
        "total_turns": 0,
        "runner_pid": None,
        "runner_pgid": None,
        "agents": {
            lead_name: {
                "name": lead_name,
                "role": lead_name,
                "external": external_lead,
                "backend": backend_norm,
                "model": model,
                "write": True,
                "worktree": lead_wt,
                "branch": branch,
                "chat_id": "",
                "session_started": False,
                "state": "external" if external_lead else "idle",
                "turns": 0,
                "last_exit": None,
                "last_error": "",
                "pid": None,
                "created_at": now,
            }
        },
    }
    board.atomic_write_json(run_dir / "meta.json", meta)
    return run_id, run_dir, meta


def _launch_runner(run_dir: Path) -> int:
    pid = runner.spawn_detached(run_dir)

    def _set_pid(m: dict[str, Any]) -> None:
        if not m.get("runner_pid"):
            m["runner_pid"] = pid
            m["runner_pgid"] = pid

    board.update_meta(run_dir, _set_pid)
    return pid


def _bounded_failure_tail(run_dir: Path, meta: dict[str, Any]) -> str:
    lines: list[str] = [f"status: {meta.get('status', 'unknown')}"]
    if meta.get("error"):
        lines.append(f"error: {meta['error']}")
    orch = meta.get("agents", {}).get("orchestrator", {})
    if orch.get("last_exit") is not None:
        lines.append(f"orchestrator exit: {orch['last_exit']}")
    for log_cand in (run_dir / "logs" / "orchestrator.log", run_dir / "logs" / "runner.log"):
        if log_cand.is_file():
            content = [ln for ln in log_cand.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
            if content:
                lines.append("--- tail (max 20 lines) ---")
                lines.extend(content[-20:])
                return "\n".join(lines)
    posts = board.read_posts(run_dir)
    if posts:
        lines.append("--- board tail ---")
        lines.extend(board.format_post(p) for p in posts[-20:])
    return "\n".join(lines)


def _output_result(run_dir: Path, *, wait: bool) -> int:
    report_path = run_dir / "report.md"
    while True:
        meta = board.load_meta(run_dir)
        active = _is_run_active(meta)
        if not wait or not active:
            break
        time.sleep(0.2)

    if report_path.is_file():
        text = report_path.read_text(encoding="utf-8")
        if text.strip():
            sys.stdout.write(text if text.endswith("\n") else text + "\n")
            return 0

    meta = board.load_meta(run_dir)
    if _is_run_active(meta):
        _err(
            f"Run {meta['id']} is still running (turns: {meta.get('total_turns', 0)}/{meta.get('max_turns', 100)}). "
            f"Use `swarm result {meta['id']} --wait` or `swarm status {meta['id']}`."
        )
        return 2

    print(_bounded_failure_tail(run_dir, meta))
    return 1


def _cmd_start(args: argparse.Namespace) -> int:
    brief = _read_brief(args.brief, args.brief_text)
    if not brief:
        _err("Brief required: pass --brief PATH|-, text args, or pipe via stdin.")
        return 2
    orch_backend, orch_model, w_backend, w_model = config.resolve_start_defaults(
        backend=args.backend,
        model=args.model,
        worker_backend=args.worker_backend,
        worker_model=args.worker_model,
    )
    run_id, run_dir, meta = _init_run_storage(
        mode="3-tier",
        lead_name="orchestrator",
        external_lead=False,
        backend_name=orch_backend,
        model=orch_model,
        worker_backend=w_backend,
        worker_model=w_model,
        max_turns=args.max_turns,
        brief_text=brief,
    )
    board.post_message(run_dir, "user", f"@orchestrator Run {run_id} started (brief in $SWARM_DIR/brief.md).")
    _launch_runner(run_dir)
    if args.wait:
        return _output_result(run_dir, wait=True)
    snap_note = " (snapshotted uncommitted changes)" if meta["snapshotted"] else ""
    branch_line = f"{meta['branch']}{snap_note}" if meta["branch"] else "(non-git)"
    print(f"id: {run_id}")
    print(f"branch: {branch_line}")
    print(f"orchestrator: {orch_backend} ({orch_model or 'cli default'})")
    print(f"workers: {w_backend} ({w_model or 'cli default'})")
    print(f"watch: swarm watch {run_id} | result: swarm result {run_id} --wait")
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    w_backend, w_model = config.resolve_role(
        "worker",
        backend_override=args.backend,
        model_override=args.model,
    )
    run_id, run_dir, meta = _init_run_storage(
        mode="2-tier",
        lead_name="coordinator",
        external_lead=True,
        backend_name=w_backend,
        model=w_model,
        worker_backend=w_backend,
        worker_model=w_model,
        max_turns=args.max_turns,
    )
    _launch_runner(run_dir)
    lead = meta["agents"]["coordinator"]
    snap_note = " (snapshotted uncommitted changes)" if meta["snapshotted"] else ""
    branch_line = f"{meta['branch']}{snap_note}" if meta["branch"] else "(non-git)"
    print(f"id: {run_id}")
    print(f"branch: {branch_line}")
    print(f"workers: {w_backend} ({w_model or 'cli default'})")
    print(f"worktree: {lead['worktree']}")
    print(f"dir: {run_dir}")
    return 0


def _cmd_add(args: argparse.Namespace) -> int:
    name = args.name.strip().lower()
    if not board.AGENT_NAME_RE.fullmatch(name) or name in _RESERVED_NAMES:
        _err(f"Invalid worker name {args.name!r} (use lowercase a-z0-9_- and avoid reserved names).")
        return 2
    brief = _read_brief(args.brief, args.brief_text)
    if not brief:
        _err("Worker brief required (pass positional text, --brief PATH|-, or pipe stdin).")
        return 2

    run_dir = _resolve_run_dir(args.run)
    meta = board.load_meta(run_dir)
    if not _is_run_active(meta):
        _err(f"Run {meta['id']} is not active (status: {meta.get('status', 'unknown')}).")
        return 2
    if name in meta.get("agents", {}):
        _err(f"Agent {name!r} already exists in run {meta['id']}.")
        return 2

    backend_name, model = config.resolve_add_worker(
        meta,
        backend_override=args.backend,
        model_override=args.model,
    )
    lead_key = "orchestrator" if meta.get("mode") == "3-tier" else "coordinator"
    sender = _default_sender(meta, None)
    parent_ag = meta["agents"].get(sender, meta["agents"][lead_key])
    parent_wt = str(parent_ag["worktree"])
    parent_branch = str(parent_ag.get("branch") or meta.get("branch", ""))
    repo_raw = str(meta.get("repo_root", ""))
    repo_root = Path(repo_raw) if repo_raw else None
    run_branch = str(meta.get("branch", ""))

    if args.write and repo_root is not None and run_branch:
        worker_branch = f"{run_branch}-{name}"
        worker_wt = str(
            git_ops.create_worktree(
                repo_root,
                git_ops.agent_worktree_path(meta["id"], name),
                worker_branch,
                start_point=parent_branch or run_branch,
            )
        )
    else:
        worker_branch = parent_branch
        worker_wt = parent_wt

    body = brief if name in board.parse_mentions(brief, sender) else f"@{name} {brief}"
    entry = board.post_message(run_dir, sender, body)
    board.set_cursor(run_dir, name, max(0, entry["seq"] - 1))

    def _register(m: dict[str, Any]) -> None:
        if name in m["agents"]:
            raise ValueError(f"Agent {name!r} already exists in run {m['id']}.")
        m["agents"][name] = {
            "name": name,
            "role": "worker",
            "added_by": sender,
            "external": False,
            "backend": backend_name,
            "model": model,
            "write": bool(args.write),
            "worktree": worker_wt,
            "branch": worker_branch,
            "chat_id": "",
            "session_started": False,
            "state": "idle",
            "turns": 0,
            "last_exit": None,
            "last_error": "",
            "pid": None,
            "created_at": board.utc_now(),
        }

    board.update_meta(run_dir, _register)

    mode_str = "write" if args.write else "read-only"
    model_part = f", model={model}" if model else ""
    print(f"added {name} ({backend_name}{model_part}, {mode_str}, branch={worker_branch or 'none'}, worktree={worker_wt}) #{entry['seq']}")
    return 0


def _cmd_post(args: argparse.Namespace) -> int:
    tokens = list(args.text)
    run_id = args.run
    if not run_id and not os.environ.get("SWARM_DIR") and not os.environ.get("SWARM_RUN_ID") and tokens:
        cand = git_ops.swarm_state_root() / tokens[0]
        if (cand / "meta.json").is_file() and (len(tokens) >= 2 or not sys.stdin.isatty()):
            run_id = tokens.pop(0)

    run_dir = _resolve_run_dir(run_id)
    meta = board.load_meta(run_dir)
    sender = _default_sender(meta, args.as_agent)

    if tokens == ["-"] or (not tokens and not sys.stdin.isatty()):
        body = sys.stdin.read().strip()
    else:
        body = " ".join(tokens).strip()
    if not body:
        _err("Empty message.")
        return 2

    entry = board.post_message(run_dir, sender, body)
    matched, _, _ = board.unread_mentions(run_dir, sender)
    unread_ids = [f"#{p['seq']}" for p in matched if p["seq"] != entry["seq"]]
    if unread_ids:
        print(f"#{entry['seq']} (unread @mentions: {', '.join(unread_ids)})")
    else:
        print(f"#{entry['seq']}")
    return 0


def _cmd_read(args: argparse.Namespace) -> int:
    run_dir = _resolve_run_dir(args.run, allow_inactive=True)
    meta = board.load_meta(run_dir)
    agent = _default_sender(meta, args.as_agent)
    posts = board.read_posts(run_dir)

    if args.seqs:
        wanted: list[int] = []
        for raw in args.seqs.split(","):
            raw = raw.strip().lstrip("#")
            if raw:
                wanted.append(int(raw))
        by_seq = {p["seq"]: p for p in posts}
        selected = [by_seq[s] for s in wanted if s in by_seq]
        if selected:
            print(board.format_posts(selected))
        return 0

    after = args.since if args.since is not None else board.get_cursor(run_dir, agent)
    unseen = [p for p in posts if p["seq"] > after]
    if not unseen:
        return 0
    batch_max = max(p["seq"] for p in unseen)

    if args.mentions:
        matched, skipped, _ = board.unread_mentions(run_dir, agent, after_seq=after)
        if matched or skipped:
            print(board.format_posts(matched, skipped))
    else:
        print(board.format_posts(unseen))

    ag = meta.get("agents", {}).get(agent)
    if ag is None or ag.get("external"):
        board.advance_cursor(run_dir, agent, batch_max)
    return 0


def _cmd_wait(args: argparse.Namespace) -> int:
    run_dir = _resolve_run_dir(args.run, allow_inactive=True)
    meta = board.load_meta(run_dir)
    agent = _default_sender(meta, args.as_agent)

    matched, skipped, batch_max, reason = board.wait_for_posts(
        run_dir,
        agent,
        any_post=bool(args.any),
        timeout=args.timeout,
    )
    if matched:
        board.advance_cursor(run_dir, agent, batch_max)
        print(board.format_posts(matched, None if args.any else skipped))
        return 0
    if reason == "timeout":
        _err("Timed out waiting for board messages.")
        return 124
    _err(f"Run {meta['id']} ended ({reason}).")
    return 0 if reason == "done" else 1


def _cmd_status(args: argparse.Namespace) -> int:
    run_dir = _resolve_run_dir(args.id or args.run, allow_inactive=True)
    meta = board.load_meta(run_dir)
    status = str(meta.get("status", "unknown"))
    rpid = meta.get("runner_pid")
    if status in ("starting", "running") and rpid and not _pid_alive(rpid):
        status = f"{status} (runner dead)"
    posts = board.read_posts(run_dir)
    report_ready = (run_dir / "report.md").is_file() and bool((run_dir / "report.md").read_text(encoding="utf-8").strip())

    print(f"id:      {meta['id']} ({meta.get('mode', '?')})")
    print(f"status:  {status}")
    print(f"branch:  {meta.get('branch') or '(non-git)'}{' [snapshot]' if meta.get('snapshotted') else ''}")
    wb = str(meta.get("worker_backend") or meta.get("default_backend") or "-")
    wm = str(meta.get("worker_model") if "worker_model" in meta else meta.get("default_model", ""))
    print(f"workers: {wb} ({wm or 'cli default'})")
    print(f"turns:   {meta.get('total_turns', 0)}/{meta.get('max_turns', 100)} | posts: {len(posts)} | report: {'yes' if report_ready else 'no'}")
    print(f"dir:     {run_dir}")
    print("agents:")
    agents = meta.get("agents", {})
    name_w = max([16, *(len(n) for n in agents)])
    backend_w = max([7, *(len(str(ag.get("backend", "?"))) for ag in agents.values())])
    model_w = max([16, *(len(str(ag.get("model") or "-")) for ag in agents.values())])
    for name, ag in agents.items():
        model = str(ag.get("model") or "-")
        rw = "write" if ag.get("write") else "ro"
        cid = ag.get("chat_id") or "-"
        ex = "-" if ag.get("last_exit") is None else str(ag["last_exit"])
        print(
            f"  {name:<{name_w}} {str(ag.get('backend', '?')):<{backend_w}} {model:<{model_w}} {rw:<5} "
            f"{str(ag.get('state', '?')):<9} turns={ag.get('turns', 0)} exit={ex} chat={cid}"
        )
    return 0


def _cmd_result(args: argparse.Namespace) -> int:
    run_dir = _resolve_run_dir(args.id or args.run, allow_inactive=True)
    return _output_result(run_dir, wait=bool(args.wait))


def _cmd_watch(args: argparse.Namespace) -> int:
    run_dir = _resolve_run_dir(args.id or args.run, allow_inactive=True)
    seen = 0
    try:
        while True:
            posts = board.read_posts(run_dir)
            for post in posts:
                if post["seq"] > seen:
                    print(board.format_post(post), flush=True)
                    seen = post["seq"]
            if args.no_follow:
                return 0
            meta = board.load_meta(run_dir)
            if not _is_run_active(meta):
                # Drain any last posts written right before exit.
                for post in board.read_posts(run_dir):
                    if post["seq"] > seen:
                        print(board.format_post(post), flush=True)
                        seen = post["seq"]
                print(f"[swarm {meta['id']} {meta.get('status')}]", flush=True)
                return 0
            time.sleep(0.25)
    except KeyboardInterrupt:
        return 0


def _cmd_finish(args: argparse.Namespace) -> int:
    run_dir = _resolve_run_dir(args.id or args.run, allow_inactive=True)
    meta = board.load_meta(run_dir)

    def _mark_done(m: dict[str, Any]) -> None:
        m["status"] = "done"

    meta = board.update_meta(run_dir, _mark_done)
    _stop_runner_processes(meta)

    repo_raw = str(meta.get("repo_root", ""))
    repo_root = Path(repo_raw) if repo_raw else None
    wt_paths = [str(a.get("worktree", "")) for a in meta.get("agents", {}).values()]
    git_ops.prune_run_worktrees(repo_root, meta["id"], wt_paths)

    def _clear_pids(m: dict[str, Any]) -> None:
        m["status"] = "done"
        for ag in m.get("agents", {}).values():
            ag["pid"] = None
            if not ag.get("external") and ag.get("state") in ("running", "idle"):
                ag["state"] = "done"

    board.update_meta(run_dir, _clear_pids)
    print(f"finished {meta['id']} (branch: {meta.get('branch') or 'none'}, worktrees pruned)")
    return 0


def _cmd_kill(args: argparse.Namespace) -> int:
    name = args.name.strip().lower()
    run_dir = _resolve_run_dir(args.run)
    meta = board.load_meta(run_dir)
    agents = meta.get("agents", {})
    if name not in agents:
        _err(f"Agent {name!r} not found in run {meta['id']}.")
        return 2
    target = agents[name]
    if target.get("role") in ("orchestrator", "coordinator") or target.get("external"):
        _err(f"Cannot kill lead agent {name!r}; use `swarm stop` or `swarm finish`.")
        return 2

    caller = os.environ.get("SWARM_AGENT", "").strip().lower()
    if caller and caller not in ("orchestrator", "coordinator", "user"):
        if str(target.get("added_by", "")).strip().lower() != caller:
            _err(f"Worker {caller!r} may only kill helpers it added (cannot kill {name!r}).")
            return 2

    if target.get("state") == "killed":
        print(f"already killed {name}")
        return 0

    pid = target.get("pid")
    target_wt = str(target.get("worktree", ""))

    def _mark_killed(m: dict[str, Any]) -> None:
        if name in m["agents"]:
            m["agents"][name]["state"] = "killed"
            m["agents"][name]["pid"] = None

    meta = board.update_meta(run_dir, _mark_killed)

    if pid and _pid_alive(pid) and int(pid) != os.getpid():
        try:
            os.kill(int(pid), signal.SIGTERM)
        except OSError:
            pass
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and _pid_alive(pid):
            time.sleep(0.05)
        if _pid_alive(pid):
            try:
                os.kill(int(pid), signal.SIGKILL)
            except OSError:
                pass

    wt_removed = False
    repo_raw = str(meta.get("repo_root", ""))
    repo_root = Path(repo_raw) if repo_raw else None
    shared_wt = any(
        other != name
        and ag.get("state") != "killed"
        and str(ag.get("worktree", "")) == target_wt
        for other, ag in meta.get("agents", {}).items()
    )
    if target.get("write") and repo_root is not None and target_wt and not shared_wt:
        git_ops.remove_worktree(repo_root, Path(target_wt))
        wt_removed = True

    note = " (worktree removed; branch preserved)" if wt_removed else ""
    print(f"killed {name}{note}")
    return 0


def _cmd_stop(args: argparse.Namespace) -> int:
    run_dir = _resolve_run_dir(args.id or args.run, allow_inactive=True)
    meta = board.load_meta(run_dir)
    _stop_runner_processes(meta)

    def _mark_stopped(m: dict[str, Any]) -> None:
        if m.get("status") != "done":
            m["status"] = "stopped"
        for ag in m.get("agents", {}).values():
            ag["pid"] = None
            if not ag.get("external") and ag.get("state") in ("running", "idle"):
                ag["state"] = "stopped"

    meta = board.update_meta(run_dir, _mark_stopped)
    print(f"stopped {meta['id']}")
    takeovers: list[str] = []
    for name, ag in meta.get("agents", {}).items():
        if ag.get("external") or ag.get("state") == "killed":
            continue
        cid = str(ag.get("chat_id", ""))
        wt = str(ag.get("worktree", ""))
        backend_name = str(ag.get("backend", meta.get("default_backend", "cursor")))
        if cid:
            takeovers.append(f"  {name}: {backends.takeover_command(backend_name, wt, cid)}")
        else:
            takeovers.append(f"  {name}: (no session ID captured; worktree: {wt})")
    if takeovers:
        print("resume commands:")
        for line in takeovers:
            print(line)
    return 0


def _cmd_clean(args: argparse.Namespace) -> int:
    state_root = git_ops.swarm_state_root()
    if args.all:
        removed = 0
        for rdir, meta in _list_runs(state_root):
            if _is_run_active(meta):
                continue
            repo_raw = str(meta.get("repo_root", ""))
            wt_paths = [str(a.get("worktree", "")) for a in meta.get("agents", {}).values()]
            git_ops.prune_run_worktrees(Path(repo_raw) if repo_raw else None, meta["id"], wt_paths)
            shutil.rmtree(rdir, ignore_errors=True)
            removed += 1
        print(f"cleaned {removed} run(s)")
        return 0

    run_dir = _resolve_run_dir(args.id, allow_inactive=True)
    meta = board.load_meta(run_dir)
    if _is_run_active(meta):
        _err(f"Run {meta['id']} is still active; run `swarm stop {meta['id']}` first.")
        return 2
    repo_raw = str(meta.get("repo_root", ""))
    wt_paths = [str(a.get("worktree", "")) for a in meta.get("agents", {}).values()]
    git_ops.prune_run_worktrees(Path(repo_raw) if repo_raw else None, meta["id"], wt_paths)
    shutil.rmtree(run_dir, ignore_errors=True)
    print(f"cleaned {meta['id']}")
    return 0


def _cmd_ui(args: argparse.Namespace) -> int:
    state_root = git_ops.swarm_state_root()
    initial_run_id = ""
    requested = (args.id or args.run or "").strip()
    if requested:
        is_simple_id = (
            "/" not in requested
            and "\\" not in requested
            and "\x00" not in requested
            and ".." not in requested
            and requested not in {".", ".."}
        )
        candidate = (state_root / requested) if is_simple_id else None
        if candidate is not None and (candidate / "meta.json").is_file():
            initial_run_id = candidate.name
        else:
            direct = Path(requested)
            if (direct / "meta.json").is_file():
                resolved = direct.resolve()
                state_root = resolved.parent
                initial_run_id = resolved.name
            else:
                raise FileNotFoundError(f"Run not found: {requested}")

    # Lazy import so normal `swarm` CLI invocations stay instant.
    from swarm_cli.server import serve_ui

    serve_ui(
        state_root,
        initial_run_id=initial_run_id,
        host=args.host,
        port=args.port,
        open_browser=not args.no_open,
        allow_steer=bool(args.steer),
    )
    return 0


def _print_config_summary(summary: dict[str, Any]) -> None:
    shipped_state = "exists" if summary["shipped_exists"] else "missing"
    user_state = "exists" if summary["user_exists"] else "not created"
    print(f"shipped_config:  {summary['shipped_config']} ({shipped_state})")
    print(f"user_config:     {summary['user_config']} ({user_state})")
    print(f"default_backend: {summary['default_backend']}")
    print("roles:")
    for role_name in config.VALID_ROLES:
        rcfg = summary["roles"][role_name]
        model_label = rcfg["model"] or "(cli default)"
        print(f"  {role_name:<14} {rcfg['backend']:<8} {model_label}")
    print("backends:")
    for b_name in backends.VALID_BACKENDS:
        bcfg = summary["backends"][b_name]
        model_label = bcfg["model"] or "(cli default)"
        print(f"  {b_name:<14} {model_label}")
    env_overrides = summary.get("env_overrides") or {}
    if env_overrides:
        print("env_overrides:")
        for k, v in env_overrides.items():
            print(f"  {k}={v}")


def _cmd_config_show(args: argparse.Namespace) -> int:
    summary = config.effective_summary()
    as_json = bool(getattr(args, "as_json", False) or getattr(args, "show_json", False))
    if as_json:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    else:
        _print_config_summary(summary)
    return 0


def _cmd_config_path(_args: argparse.Namespace) -> int:
    print(config.user_config_path())
    return 0


def _cmd_config_set(args: argparse.Namespace) -> int:
    if args.role and args.backend_default:
        raise ValueError("Pass --role and --backend-default in separate `swarm config set` commands.")
    if args.backend and not args.role:
        raise ValueError("--backend requires --role (use --default-backend for global default).")
    if args.model is not None and not args.role and not args.backend_default:
        raise ValueError("--model requires --role or --backend-default.")
    if args.backend_default and args.model is None:
        raise ValueError("--backend-default requires --model (pass --model \"\" to clear).")
    if args.role and args.backend is None and args.model is None:
        raise ValueError("--role requires at least one of --backend or --model.")
    if args.default_backend is None and not args.role and not args.backend_default:
        raise ValueError("Nothing to set; pass --default-backend, --role, or --backend-default.")

    target, _ = config.update_user_config(
        default_backend=args.default_backend,
        role=args.role,
        role_backend=args.backend,
        role_model=args.model if args.role else None,
        backend_default=args.backend_default,
        backend_model=args.model if args.backend_default else None,
    )
    print(f"updated: {target}")
    _print_config_summary(config.effective_summary())
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Construct the unified `swarm` CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="swarm",
        description="Lightweight multi-CLI agent swarm (cursor, claude, codex, agy).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_start = sub.add_parser("start", help="Start a 3-tier swarm (Main -> Orchestrator -> Workers)")
    p_start.add_argument("--brief", help="Path to brief file, or '-' for stdin")
    p_start.add_argument(
        "--backend",
        choices=backends.VALID_BACKENDS,
        help="Orchestrator CLI backend (also default worker backend unless --worker-backend is set)",
    )
    p_start.add_argument("--model", default=None, help="Orchestrator model slug (pass \"\" for CLI default)")
    p_start.add_argument(
        "--worker-backend",
        choices=backends.VALID_BACKENDS,
        help="Default CLI backend for workers spawned in this run",
    )
    p_start.add_argument(
        "--worker-model",
        default=None,
        help="Default model slug for workers spawned in this run (pass \"\" for CLI default)",
    )
    p_start.add_argument("--max-turns", type=int, default=100, help="Total turn cap (default: 100)")
    p_start.add_argument("--wait", action="store_true", help="Wait for completion and print report.md")
    p_start.add_argument("brief_text", nargs="*", help="Inline brief text if --brief is omitted")
    p_start.set_defaults(func=_cmd_start)

    p_init = sub.add_parser("init", help="Start a 2-tier swarm (Main IS Coordinator -> Workers)")
    p_init.add_argument("--backend", choices=backends.VALID_BACKENDS, help="Default CLI backend for added workers")
    p_init.add_argument("--model", default=None, help="Default model slug for added workers (pass \"\" for CLI default)")
    p_init.add_argument("--max-turns", type=int, default=100, help="Total turn cap (default: 100)")
    p_init.set_defaults(func=_cmd_init)

    p_add = sub.add_parser("add", help="Add a worker to an active swarm run")
    p_add.add_argument("name", help="Worker roster name (lowercase a-z0-9_-)")
    p_add.add_argument("--run", help="Run ID (auto-resolved if omitted)")
    p_add.add_argument("--write", action="store_true", help="Give worker its own git branch/worktree")
    p_add.add_argument("--backend", choices=backends.VALID_BACKENDS, help="Override CLI backend for this worker")
    p_add.add_argument("--model", default=None, help="Override model for this worker")
    p_add.add_argument("--brief", help="Path to worker brief file, or '-' for stdin")
    p_add.add_argument("brief_text", nargs="*", help="Worker brief text")
    p_add.set_defaults(func=_cmd_add)

    p_post = sub.add_parser("post", help="Post a message to the swarm board")
    p_post.add_argument("--run", help="Run ID (auto-resolved if omitted)")
    p_post.add_argument("--as", dest="as_agent", help="Sender name override")
    p_post.add_argument("text", nargs="*", help="[ID] message text, or '-' to read stdin")
    p_post.set_defaults(func=_cmd_post)

    p_read = sub.add_parser("read", help="Read messages from the swarm board")
    p_read.add_argument("--run", help="Run ID (auto-resolved if omitted)")
    p_read.add_argument("--as", dest="as_agent", help="Reader name override")
    p_read.add_argument("--since", type=int, default=None, help="Read posts after seq N")
    p_read.add_argument("--seqs", help="Comma-separated seq IDs to fetch (does not advance cursor)")
    p_read.add_argument("--mentions", action="store_true", help="Filter to @mentions + skipped-range hint")
    p_read.set_defaults(func=_cmd_read)

    p_wait = sub.add_parser("wait", help="Wait for new board messages (for 2-tier coordinator)")
    p_wait.add_argument("--run", help="Run ID (auto-resolved if omitted)")
    p_wait.add_argument("--as", dest="as_agent", help="Waiter name override")
    p_wait.add_argument("--any", action="store_true", help="Wake on any non-self post instead of @mentions")
    p_wait.add_argument("--timeout", type=float, default=None, help="Timeout in seconds")
    p_wait.set_defaults(func=_cmd_wait)

    p_status = sub.add_parser("status", help="Show swarm run and agent status")
    p_status.add_argument("id", nargs="?", help="Run ID (auto-resolved if omitted)")
    p_status.add_argument("--run", help="Run ID alias")
    p_status.set_defaults(func=_cmd_status)

    p_result = sub.add_parser("result", help="Print ONLY report.md (context firewall)")
    p_result.add_argument("id", nargs="?", help="Run ID (auto-resolved if omitted)")
    p_result.add_argument("--run", help="Run ID alias")
    p_result.add_argument("--wait", action="store_true", help="Block until run completes")
    p_result.set_defaults(func=_cmd_result)

    p_watch = sub.add_parser("watch", help="Live tail of board.jsonl")
    p_watch.add_argument("id", nargs="?", help="Run ID (auto-resolved if omitted)")
    p_watch.add_argument("--run", help="Run ID alias")
    p_watch.add_argument("--no-follow", action="store_true", help="Print existing posts and exit")
    p_watch.set_defaults(func=_cmd_watch)

    p_finish = sub.add_parser("finish", help="Finish a 2-tier run, prune worktrees, keep swarm/<id> branch")
    p_finish.add_argument("id", nargs="?", help="Run ID (auto-resolved if omitted)")
    p_finish.add_argument("--run", help="Run ID alias")
    p_finish.set_defaults(func=_cmd_finish)

    p_kill = sub.add_parser("kill", help="Permanently retire a worker (kills active turn, removes its write worktree)")
    p_kill.add_argument("name", help="Worker name to kill permanently")
    p_kill.add_argument("--run", help="Run ID (auto-resolved if omitted)")
    p_kill.set_defaults(func=_cmd_kill)

    p_stop = sub.add_parser("stop", help="Stop runner PGID and print safe post-stop resume commands")
    p_stop.add_argument("id", nargs="?", help="Run ID (auto-resolved if omitted)")
    p_stop.add_argument("--run", help="Run ID alias")
    p_stop.set_defaults(func=_cmd_stop)

    p_clean = sub.add_parser("clean", help="Remove finished/stopped run state and stray worktrees")
    p_clean.add_argument("id", nargs="?", help="Run ID (auto-resolved if omitted)")
    p_clean.add_argument("--all", action="store_true", help="Clean all finished/stopped/failed runs")
    p_clean.set_defaults(func=_cmd_clean)

    p_ui = sub.add_parser("ui", help="Launch offline live Swarm Board web viewer (read-only by default)")
    p_ui.add_argument("id", nargs="?", help="Initial run ID to focus (defaults to latest active/recent run)")
    p_ui.add_argument("--run", help="Run ID alias")
    p_ui.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_ui.add_argument("--port", type=int, default=8766, help="Bind port (default: 8766)")
    p_ui.add_argument("--steer", action="store_true", help="Enable live POST composer to steer the board from the UI")
    p_ui.add_argument("--no-open", dest="no_open", action="store_true", help="Do not open a web browser automatically")
    p_ui.set_defaults(func=_cmd_ui)

    p_config = sub.add_parser("config", help="Show or update role/backend model defaults")
    p_config.add_argument("--json", dest="as_json", action="store_true", default=False, help="Output resolved config as JSON")
    p_config.set_defaults(func=_cmd_config_show, config_action="show")
    cfg_sub = p_config.add_subparsers(dest="config_action")

    p_cfg_show = cfg_sub.add_parser("show", help="Show active config paths and resolved effective defaults")
    p_cfg_show.add_argument("--json", dest="show_json", action="store_true", default=False, help="Output resolved config as JSON")
    p_cfg_show.set_defaults(func=_cmd_config_show)

    p_cfg_path = cfg_sub.add_parser("path", help="Print user/host override config path")
    p_cfg_path.set_defaults(func=_cmd_config_path)

    p_cfg_set = cfg_sub.add_parser("set", help="Atomically update user/host override config")
    p_cfg_set.add_argument("--default-backend", choices=backends.VALID_BACKENDS, help="Set fallback default backend")
    p_cfg_set.add_argument("--role", choices=config.VALID_ROLES, help="Role to update (orchestrator or worker)")
    p_cfg_set.add_argument("--backend", choices=backends.VALID_BACKENDS, help="Backend for --role")
    p_cfg_set.add_argument("--model", default=None, help="Model slug for --role or --backend-default (pass \"\" to clear)")
    p_cfg_set.add_argument("--backend-default", choices=backends.VALID_BACKENDS, help="Backend whose fallback model to set")
    p_cfg_set.set_defaults(func=_cmd_config_set)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return int(args.func(args))
    except (FileNotFoundError, ValueError, git_ops.GitError, TimeoutError) as exc:
        _err(str(exc))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
