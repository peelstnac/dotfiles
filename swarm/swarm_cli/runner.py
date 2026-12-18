"""Disposable per-run runner driving stateless-sleep resumable agent turns."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any, IO

from swarm_cli import backends, board, git_ops

_SWARM_PKG_ROOT = Path(__file__).resolve().parents[1]
_SWARM_BIN_DIR = _SWARM_PKG_ROOT / "bin"


@dataclass
class ActiveTurn:
    """Tracks one in-flight headless agent turn."""

    agent: str
    backend: str
    proc: subprocess.Popen[bytes]
    batch_max: int
    turn_num: int
    out_path: Path
    err_path: Path
    in_path: Path | None
    out_f: IO[bytes]
    err_f: IO[bytes]
    in_f: IO[bytes] | None


def _tail_lines(text: str, max_lines: int = 20) -> str:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return "\n".join(lines[-max_lines:])


def _build_prompt(
    meta: dict[str, Any],
    agent_info: dict[str, Any],
    run_dir: Path,
    matched: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
) -> str:
    """Build turn prompt: tiny turn-1 prelude + brief/messages; turn 2+ delta only."""
    name = agent_info["name"]
    is_first = int(agent_info.get("turns", 0)) == 0
    delta = board.format_posts(matched, skipped)

    if not is_first:
        return f"--- New Board Messages ---\n{delta}\n"

    run_id = meta["id"]
    wt = agent_info.get("worktree", "")
    branch = agent_info.get("branch", "") or "(non-git)"
    lead = "orchestrator" if meta.get("mode") == "3-tier" else "coordinator"

    if agent_info.get("role") == "orchestrator":
        brief_path = run_dir / "brief.md"
        brief_text = brief_path.read_text(encoding="utf-8").strip() if brief_path.is_file() else ""
        wb = str(meta.get("worker_backend") or meta.get("default_backend") or "cursor")
        wm = str(meta.get("worker_model") if "worker_model" in meta else meta.get("default_model", ""))
        worker_default_str = f"{wb}/{wm}" if wm else f"{wb} (cli default)"
        prelude = (
            f"You are `orchestrator` in swarm run `{run_id}`.\n"
            f"- Worktree: `{wt}` (integration branch: `{branch}`) | "
            f"State: `$SWARM_DIR` (`{run_dir}`; bulky outputs -> `$SWARM_DIR/artifacts/`)\n"
            f"- Verbs:\n"
            f"  - `swarm add <name> [--write] [--backend B] [--model M] \"<brief>\"` "
            f"(default worker: `{worker_default_str}`; omit `--backend`/`--model` to inherit it, or override when the brief requests a specific mix; "
            f"`--write` creates branch `swarm/{run_id}-<name>` & isolated worktree; omit `--write` for readers/verifiers sharing your worktree)\n"
            f"  - `swarm post \"<msg>\"` | `swarm read [--since N | --seqs 3,7 | --mentions]` | "
            f"`swarm kill <name>` (permanent; land branch first)\n"
            f"- Principles:\n"
            f"  - Do not do technical work inline: delegate coding, investigations, builds/tests, and review fixes to workers; "
            f"your job is to read, judge, decide, and land branches.\n"
            f"  - Size leanly to genuinely independent slices; name workers for their job (never `agent-1`); "
            f"declare explicit file ownership and do-not-touch bounds so two workers never edit the same file.\n"
            f"  - Briefs are public and self-contained (workers start fresh): state what each worker owns, must not touch, "
            f"and what done looks like. Tell workers to prefix final completion posts with `[done]` after `@target` (e.g. `@verifier [done] ...`).\n"
            f"  - Pair authors (`--write`) with independent verifiers (~1 per 2-4 authors, no `--write`); "
            f"verifier reports by `@name` and author fixes.\n"
            f"  - `@name` is a wakeup doorbell, never a CC: prefer direct peer handoffs (`author <-> verifier`) without CC'ing `@orchestrator`; "
            f"reserve `@all` for swarm-wide decisions/contracts.\n"
            f"  - Refer to prior posts by `#seq` (`swarm read --seqs`) — never copy-paste summaries across messages. "
            f"Reuse idle workers by `@name`; ending your turn sleeps at 0 tokens until `@orchestrator` is mentioned.\n"
            f"  - Land `--write` worker branches (`swarm/{run_id}-<name>`) onto `{branch}` and verify before writing "
            f"the concise final report to `$SWARM_DIR/report.md`.\n"
        )
        parts = [prelude]
        if brief_text:
            parts.append(f"--- Task Brief ---\n{brief_text}")
        if delta:
            parts.append(f"--- Board ---\n{delta}")
        return "\n\n".join(parts) + "\n"

    mode_str = "write" if agent_info.get("write") else "read-only"
    added_by = str(agent_info.get("added_by", "")).strip()
    report_to = added_by if added_by and added_by in meta.get("agents", {}) else lead
    prelude = (
        f"You are `{name}` in swarm run `{run_id}` (report to: `@{report_to}`).\n"
        f"- Worktree: `{wt}` (branch: `{branch}`, mode: `{mode_str}`) | "
        f"State: `$SWARM_DIR` (`{run_dir}`; bulky outputs -> `$SWARM_DIR/artifacts/`)\n"
        f"- Verbs:\n"
        f"  - `swarm post \"<msg>\"` | `swarm read [--since N | --seqs 3,7 | --mentions]`\n"
        f"  - `swarm add <name> [--write] [--backend B] [--model M] \"<brief>\"` & `swarm kill <name>` "
        f"(if your slice splits cleanly; helpers report back to `@{name}` and you integrate them)\n"
        f"- Principles:\n"
        f"  - Ending your turn sleeps at 0 tokens until `@{name}` or `@all` is mentioned.\n"
        f"  - `@name` is a wakeup doorbell, never a CC: tag only the peer(s) who act next "
        f"(do not CC `@{lead}` on peer handoffs); reserve `@all` for swarm-wide rules/contracts.\n"
        f"  - Prefix final completion posts with `[done]` after `@target` (e.g. `@{report_to} [done] <summary>`).\n"
        f"  - Cite prior board posts by `#seq` (`swarm read --seqs`) instead of copy-pasting.\n"
        f"  - If `--write`, commit your changes on `{branch}` before handing off.\n"
    )
    return f"{prelude}\n--- New Board Messages ---\n{delta}\n"


def _agent_env(meta: dict[str, Any], agent_info: dict[str, Any], run_dir: Path) -> dict[str, str]:
    """Export required swarm environment variables and ensure swarm/bin is on PATH."""
    env = os.environ.copy()
    env["SWARM_DIR"] = str(run_dir)
    env["SWARM_AGENT"] = str(agent_info["name"])
    env["SWARM_RUN_ID"] = str(meta["id"])
    env["SWARM_WORKTREE"] = str(agent_info.get("worktree", ""))
    env["SWARM_BRANCH"] = str(agent_info.get("branch", ""))
    bin_str = str(_SWARM_BIN_DIR)
    cur_path = env.get("PATH", "")
    parts = cur_path.split(os.pathsep) if cur_path else []
    if bin_str not in parts:
        env["PATH"] = f"{bin_str}{os.pathsep}{cur_path}" if cur_path else bin_str
    pkg_str = str(_SWARM_PKG_ROOT)
    cur_py = env.get("PYTHONPATH", "")
    py_parts = cur_py.split(os.pathsep) if cur_py else []
    if pkg_str not in py_parts:
        env["PYTHONPATH"] = f"{pkg_str}{os.pathsep}{cur_py}" if cur_py else pkg_str
    return env


def _terminate_active(active: dict[str, ActiveTurn], logs_dir: Path | None = None, grace: float = 1.5) -> None:
    """Terminate all active worker subprocesses cleanly and flush their turn logs."""
    for turn in active.values():
        if turn.proc.poll() is None:
            try:
                turn.proc.terminate()
            except OSError:
                pass
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if all(t.proc.poll() is not None for t in active.values()):
            break
        time.sleep(0.05)
    for turn in active.values():
        if turn.proc.poll() is None:
            try:
                turn.proc.kill()
            except OSError:
                pass
        for fh in (turn.in_f, turn.out_f, turn.err_f):
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
        if logs_dir is not None:
            out_t = turn.out_path.read_text(encoding="utf-8", errors="replace") if turn.out_path.is_file() else ""
            err_t = turn.err_path.read_text(encoding="utf-8", errors="replace") if turn.err_path.is_file() else ""
            if out_t or err_t:
                with (logs_dir / f"{turn.agent}.log").open("a", encoding="utf-8") as lf:
                    lf.write(f"=== turn {turn.turn_num} terminated ({board.utc_now()}) ===\n")
                    if out_t:
                        lf.write(out_t + ("" if out_t.endswith("\n") else "\n"))
                    if err_t:
                        lf.write("--- stderr ---\n" + err_t + ("" if err_t.endswith("\n") else "\n"))
        for tmp in (turn.in_path, turn.out_path, turn.err_path):
            if tmp is not None:
                tmp.unlink(missing_ok=True)
    active.clear()


def _has_report(run_dir: Path) -> bool:
    report = run_dir / "report.md"
    try:
        return report.is_file() and bool(report.read_text(encoding="utf-8").strip())
    except OSError:
        return False


def _cleanup_worktrees_from_meta(meta: dict[str, Any]) -> None:
    repo_raw = meta.get("repo_root", "")
    repo_root = Path(repo_raw) if repo_raw else None
    wt_paths = [str(info.get("worktree", "")) for info in meta.get("agents", {}).values()]
    git_ops.prune_run_worktrees(repo_root, meta["id"], wt_paths)


def run_loop(run_dir: Path, *, poll_interval: float = 0.15) -> int:
    """Main per-run runner loop. Exits when run finishes, fails, or is stopped."""
    rdir = Path(run_dir)
    logs_dir = rdir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    stop_requested = False

    def _handle_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    def _mark_running(m: dict[str, Any]) -> None:
        m["runner_pid"] = os.getpid()
        try:
            m["runner_pgid"] = os.getpgid(0)
        except OSError:
            m["runner_pgid"] = os.getpid()
        if m.get("status") == "starting":
            m["status"] = "running"

    board.update_meta(rdir, _mark_running)

    active: dict[str, ActiveTurn] = {}
    max_turns_notified = False
    orch_grace_used = False
    last_stall_seq = -1
    worker_turns_completed = 0
    last_stall_worker_turns = 0
    last_2tier_check_seq = 0

    try:
        while not stop_requested:
            # 1. Reap completed agent turns.
            finished_names = [name for name, turn in active.items() if turn.proc.poll() is not None]
            for name in finished_names:
                turn = active.pop(name)
                rc = int(turn.proc.returncode or 0)
                for fh in (turn.in_f, turn.out_f, turn.err_f):
                    if fh is not None:
                        try:
                            fh.close()
                        except OSError:
                            pass

                out_text = turn.out_path.read_text(encoding="utf-8", errors="replace") if turn.out_path.is_file() else ""
                err_text = turn.err_path.read_text(encoding="utf-8", errors="replace") if turn.err_path.is_file() else ""
                for tmp in (turn.out_path, turn.err_path, turn.in_path):
                    if tmp is not None:
                        try:
                            tmp.unlink()
                        except OSError:
                            pass

                log_file = logs_dir / f"{name}.log"
                with log_file.open("a", encoding="utf-8") as lf:
                    lf.write(f"=== turn {turn.turn_num} exit={rc} ({board.utc_now()}) ===\n")
                    if out_text:
                        lf.write(out_text)
                        if not out_text.endswith("\n"):
                            lf.write("\n")
                    if err_text:
                        lf.write("--- stderr ---\n")
                        lf.write(err_text)
                        if not err_text.endswith("\n"):
                            lf.write("\n")

                parsed_cid = backends.extract_session_id(turn.backend, out_text)
                tail = _tail_lines(err_text or out_text, 20)
                posts_now = board.read_posts(rdir)
                head_seq = posts_now[-1]["seq"] if posts_now else 0

                was_killed = False

                def _on_exit(m: dict[str, Any]) -> None:
                    nonlocal was_killed
                    ag = m["agents"].get(name)
                    if not ag:
                        return
                    ag["pid"] = None
                    ag["last_exit"] = rc
                    if parsed_cid:
                        ag["chat_id"] = parsed_cid
                        ag["session_started"] = True
                    if ag.get("state") == "killed":
                        was_killed = True
                        return
                    if rc == 0:
                        ag["state"] = "idle"
                        ag["session_started"] = True
                        ag["last_error"] = ""
                        ag.pop("failed_at_seq", None)
                    else:
                        ag["state"] = "failed"
                        ag["last_error"] = tail
                        ag["failed_at_seq"] = head_seq

                meta = board.update_meta(rdir, _on_exit)
                lead = "orchestrator" if meta.get("mode") == "3-tier" else "coordinator"
                if was_killed:
                    continue
                if name != lead:
                    worker_turns_completed += 1
                if rc == 0:
                    board.advance_cursor(rdir, name, turn.batch_max)
                else:
                    if name != lead:
                        owner = str(meta["agents"].get(name, {}).get("added_by", "")).strip()
                        owner_ag = meta["agents"].get(owner) if owner else None
                        notify = (
                            owner
                            if owner_ag and owner_ag.get("state") != "killed" and owner != name
                            else lead
                        )
                        msg = f"[system] @{notify} worker `{name}` exited with code {rc}."
                        if tail:
                            msg += f"\n{tail}"
                        board.post_message(rdir, "system", msg)
                    elif meta.get("mode") == "3-tier" and not _has_report(rdir):
                        board.post_message(rdir, "system", f"[system] orchestrator exited with code {rc}.")
                        _terminate_active(active, logs_dir)

                        def _mark_failed(m: dict[str, Any]) -> None:
                            m["status"] = "failed"
                            m["error"] = f"orchestrator exited with code {rc}"
                            for ag in m["agents"].values():
                                ag["pid"] = None

                        board.update_meta(rdir, _mark_failed)
                        return 1

                # Check 3-tier completion immediately after orchestrator's turn exits.
                if meta.get("mode") == "3-tier" and name == "orchestrator" and _has_report(rdir):
                    _terminate_active(active, logs_dir)
                    _cleanup_worktrees_from_meta(meta)

                    def _mark_done(m: dict[str, Any]) -> None:
                        m["status"] = "done"
                        for ag in m["agents"].values():
                            ag["pid"] = None
                            if not ag.get("external") and ag.get("state") in ("running", "idle"):
                                ag["state"] = "done"

                    board.update_meta(rdir, _mark_done)
                    return 0

                # If orchestrator used its post-max-turns grace turn without writing report.md, stop cleanly.
                if meta.get("mode") == "3-tier" and name == "orchestrator" and orch_grace_used and not _has_report(rdir):
                    _terminate_active(active, logs_dir)

                    def _mark_capped(m: dict[str, Any]) -> None:
                        m["status"] = "stopped"
                        m["error"] = f"max-turns cap ({m.get('max_turns')}) reached without report.md"
                        for ag in m["agents"].values():
                            ag["pid"] = None
                            if not ag.get("external") and ag.get("state") in ("running", "idle"):
                                ag["state"] = "stopped"

                    board.update_meta(rdir, _mark_capped)
                    return 0

            # 2. Reload state and honor external stop/finish.
            meta = board.load_meta(rdir)
            if meta.get("status") in ("done", "stopped", "failed"):
                _terminate_active(active, logs_dir)
                return 0

            mode = meta.get("mode", "3-tier")
            lead = "orchestrator" if mode == "3-tier" else "coordinator"
            max_turns = int(meta.get("max_turns", 100))
            total_turns = int(meta.get("total_turns", 0))

            # 3. Check 3-tier completion if orchestrator is idle and report.md appeared.
            if mode == "3-tier" and "orchestrator" not in active and _has_report(rdir):
                _terminate_active(active, logs_dir)
                _cleanup_worktrees_from_meta(meta)

                def _finish_done(m: dict[str, Any]) -> None:
                    m["status"] = "done"
                    for ag in m["agents"].values():
                        ag["pid"] = None
                        if not ag.get("external") and ag.get("state") in ("running", "idle"):
                            ag["state"] = "done"

                board.update_meta(rdir, _finish_done)
                return 0

            # 4. Dispatch idle agents with unread @mentions (serialized <=1 active turn per agent).
            dispatched_any = False
            for name, ag in list(meta.get("agents", {}).items()):
                if ag.get("external") or ag.get("state") == "killed" or name in active:
                    continue
                matched, skipped, batch_max = board.unread_mentions(rdir, name)
                if not matched:
                    continue
                if ag.get("state") == "failed":
                    failed_at = int(ag.get("failed_at_seq", 0))
                    if max(p["seq"] for p in matched) <= failed_at:
                        continue

                # Enforce --max-turns fuse.
                if total_turns >= max_turns:
                    if not max_turns_notified:
                        max_turns_notified = True
                        if mode == "3-tier":
                            note = (
                                f"[system] @{lead} max-turns cap ({max_turns}) reached; "
                                f"worker turns paused. Write final $SWARM_DIR/report.md now."
                            )
                        else:
                            note = (
                                f"[system] @{lead} max-turns cap ({max_turns}) reached; "
                                f"no further worker turns will start. Run `swarm finish` or `swarm stop`."
                            )
                        board.post_message(rdir, "system", note)
                        # Re-fetch mentions so orchestrator's grace turn sees the cap notice immediately.
                        if mode == "3-tier" and name == "orchestrator":
                            matched, skipped, batch_max = board.unread_mentions(rdir, name)
                    if mode == "3-tier" and name == "orchestrator" and not orch_grace_used:
                        orch_grace_used = True
                    else:
                        continue

                # Pre-allocate chat_id before turn 1 if supported (cursor create-chat / claude uuid / mock).
                chat_id = str(ag.get("chat_id", ""))
                backend_name = str(ag.get("backend", meta.get("default_backend", "cursor")))
                wt = str(ag.get("worktree", ""))
                if not chat_id:
                    allocated = backends.allocate_chat_id(backend_name, wt)
                    if allocated:
                        chat_id = allocated

                        def _save_cid(m: dict[str, Any]) -> None:
                            if name in m["agents"]:
                                m["agents"][name]["chat_id"] = chat_id

                        meta = board.update_meta(rdir, _save_cid)
                        ag = meta["agents"][name]

                prompt = _build_prompt(meta, ag, rdir, matched, skipped)
                cmd = backends.build_turn_command(
                    backend_name,
                    worktree=wt,
                    swarm_dir=rdir,
                    prompt=prompt,
                    chat_id=chat_id,
                    model=str(ag.get("model", "")),
                    session_started=bool(ag.get("session_started", False)),
                )

                turn_num = int(ag.get("turns", 0)) + 1
                out_path = logs_dir / f".{name}.turn-{turn_num}.out"
                err_path = logs_dir / f".{name}.turn-{turn_num}.err"
                in_path: Path | None = None
                in_f: IO[bytes] | None = None
                if cmd.stdin_text is not None:
                    in_path = logs_dir / f".{name}.turn-{turn_num}.in"
                    in_path.write_text(cmd.stdin_text, encoding="utf-8")
                    in_f = in_path.open("rb")
                out_f = out_path.open("wb")
                err_f = err_path.open("wb")

                try:
                    proc = subprocess.Popen(
                        cmd.argv,
                        cwd=cmd.cwd,
                        env=_agent_env(meta, ag, rdir),
                        stdin=in_f if in_f is not None else subprocess.DEVNULL,
                        stdout=out_f,
                        stderr=err_f,
                        shell=False,
                    )
                except OSError as exc:
                    for fh in (in_f, out_f, err_f):
                        if fh is not None:
                            fh.close()
                    for tmp in (in_path, out_path, err_path):
                        if tmp is not None:
                            tmp.unlink(missing_ok=True)
                    posts_now = board.read_posts(rdir)
                    head_seq = posts_now[-1]["seq"] if posts_now else 0

                    def _mark_spawn_err(m: dict[str, Any]) -> None:
                        if name in m["agents"]:
                            m["agents"][name]["state"] = "failed"
                            m["agents"][name]["last_exit"] = 127
                            m["agents"][name]["last_error"] = str(exc)
                            m["agents"][name]["failed_at_seq"] = head_seq

                    board.update_meta(rdir, _mark_spawn_err)
                    if name != lead:
                        board.post_message(rdir, "system", f"[system] @{lead} failed to spawn `{name}`: {exc}")
                    elif mode == "3-tier":
                        def _fail_run(m: dict[str, Any]) -> None:
                            m["status"] = "failed"
                            m["error"] = f"failed to spawn orchestrator: {exc}"

                        board.update_meta(rdir, _fail_run)
                        return 1
                    continue

                active[name] = ActiveTurn(
                    agent=name,
                    backend=backend_name,
                    proc=proc,
                    batch_max=batch_max,
                    turn_num=turn_num,
                    out_path=out_path,
                    err_path=err_path,
                    in_path=in_path,
                    out_f=out_f,
                    err_f=err_f,
                    in_f=in_f,
                )
                total_turns += 1
                dispatched_any = True

                def _mark_active(m: dict[str, Any]) -> None:
                    m["total_turns"] = int(m.get("total_turns", 0)) + 1
                    if name in m["agents"]:
                        m["agents"][name]["state"] = "running"
                        m["agents"][name]["pid"] = proc.pid
                        m["agents"][name]["turns"] = turn_num

                board.update_meta(rdir, _mark_active)

            # 5. All-idle stall detection (fire once per board head seq).
            if not active and not dispatched_any and not max_turns_notified:
                posts_now = board.read_posts(rdir)
                head_seq = posts_now[-1]["seq"] if posts_now else 0
                if head_seq > last_stall_seq:
                    if mode == "3-tier":
                        orch = meta.get("agents", {}).get("orchestrator", {})
                        if (
                            int(orch.get("turns", 0)) >= 1
                            and orch.get("state") == "idle"
                            and not _has_report(rdir)
                        ):
                            entry = board.post_message(
                                rdir,
                                "system",
                                (
                                    f"[system] @orchestrator all agents are idle with no pending @mentions "
                                    f"and report.md is empty (latest post #{head_seq}). "
                                    f"Inspect recent posts with `swarm read` or write `$SWARM_DIR/report.md`."
                                ),
                            )
                            last_stall_seq = entry["seq"]
                    else:
                        coord_unread, _, _ = board.unread_mentions(rdir, "coordinator")
                        coord_mentioned_recently = any(
                            p["seq"] > last_2tier_check_seq
                            and p.get("from") != "system"
                            and board.matches_agent(p, "coordinator")
                            for p in posts_now
                        )
                        if coord_unread or coord_mentioned_recently:
                            last_stall_worker_turns = worker_turns_completed
                            last_2tier_check_seq = head_seq
                        elif worker_turns_completed > last_stall_worker_turns:
                            entry = board.post_message(
                                rdir,
                                "system",
                                (
                                    f"[system] @coordinator all workers are idle with no pending @mentions "
                                    f"(latest post #{head_seq})."
                                ),
                            )
                            last_stall_seq = entry["seq"]
                            last_2tier_check_seq = entry["seq"]
                            last_stall_worker_turns = worker_turns_completed

            time.sleep(poll_interval)
    finally:
        if active:
            _terminate_active(active, logs_dir)
        if stop_requested:
            try:
                def _mark_stopped(m: dict[str, Any]) -> None:
                    if m.get("status") not in ("done", "failed"):
                        m["status"] = "stopped"
                    for ag in m.get("agents", {}).values():
                        ag["pid"] = None
                        if not ag.get("external") and ag.get("state") == "running":
                            ag["state"] = "stopped"

                board.update_meta(rdir, _mark_stopped)
            except (OSError, ValueError):
                pass
    return 0


def spawn_detached(run_dir: Path) -> int:
    """Spawn the per-run runner detached in its own process group; return its PID."""
    rdir = Path(run_dir)
    logs_dir = rdir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / "runner.log"
    env = os.environ.copy()
    pkg_str = str(_SWARM_PKG_ROOT)
    cur_py = env.get("PYTHONPATH", "")
    py_parts = cur_py.split(os.pathsep) if cur_py else []
    if pkg_str not in py_parts:
        env["PYTHONPATH"] = f"{pkg_str}{os.pathsep}{cur_py}" if cur_py else pkg_str

    with log_path.open("ab") as log_f:
        proc = subprocess.Popen(
            [sys.executable, "-m", "swarm_cli.runner", str(rdir)],
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=log_f,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
    return proc.pid


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit("Usage: python3 -m swarm_cli.runner <run_dir>")
    raise SystemExit(run_loop(Path(sys.argv[1])))
