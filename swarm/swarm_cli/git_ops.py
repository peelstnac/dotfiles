"""Git state discovery, non-mutating dirty-tree snapshotting, and worktree management."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Sequence


class GitError(RuntimeError):
    """Raised when a required git operation fails."""


def _git(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    if check and proc.returncode != 0:
        msg = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        raise GitError(f"git {' '.join(args)} failed: {msg}")
    return proc


def git_common_dir(cwd: Path | None = None) -> Path | None:
    """Return absolute git common dir, or None if not inside a git repository."""
    proc = _git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd, check=False)
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return Path(proc.stdout.strip())


def git_toplevel(cwd: Path | None = None) -> Path | None:
    """Return git worktree top-level directory, or None if not in a git repo."""
    proc = _git(["rev-parse", "--show-toplevel"], cwd=cwd, check=False)
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return Path(proc.stdout.strip())


def swarm_state_root(cwd: Path | None = None) -> Path:
    """Return <git-common-dir>/swarm or XDG fallback when outside git."""
    common = git_common_dir(cwd)
    if common is not None:
        return common / "swarm"
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "state")
    return base / "swarm"


def worktree_base_dir() -> Path:
    """Return local non-NFS worktree root: ${SWARM_WORKTREE_DIR:-/tmp/swarm-<uid>}."""
    env_dir = os.environ.get("SWARM_WORKTREE_DIR", "").strip()
    if env_dir:
        base = Path(env_dir).expanduser()
    else:
        uid = os.getuid() if hasattr(os, "getuid") else 0
        base = Path(f"/tmp/swarm-{uid}")
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        if base.resolve() != Path(tempfile.gettempdir()).resolve():
            os.chmod(base, 0o700)
    except OSError:
        pass
    return base


def agent_worktree_path(run_id: str, agent: str) -> Path:
    """Return ephemeral local worktree path for (run_id, agent)."""
    return worktree_base_dir() / run_id / agent


def _commit_env(repo_root: Path, base_env: dict[str, str]) -> dict[str, str]:
    """Provide fallback git author/committer identity only when unconfigured."""
    env = dict(base_env)
    name = _git(["config", "user.name"], cwd=repo_root, check=False).stdout.strip()
    email = _git(["config", "user.email"], cwd=repo_root, check=False).stdout.strip()
    if not name:
        env.setdefault("GIT_AUTHOR_NAME", "swarm")
        env.setdefault("GIT_COMMITTER_NAME", "swarm")
    if not email:
        env.setdefault("GIT_AUTHOR_EMAIL", "swarm@local")
        env.setdefault("GIT_COMMITTER_EMAIL", "swarm@local")
    return env


def snapshot_branch(repo_root: Path, run_id: str) -> tuple[str, str, bool]:
    """Create branch `swarm/<run_id>` capturing HEAD + any uncommitted/untracked files.

    If the working tree is dirty or has untracked non-ignored files, stages them
    into a temporary GIT_INDEX_FILE and commits with `git commit-tree` WITHOUT
    modifying the user's working tree, real git index, or stash list.

    Returns (branch_name, commit_sha, snapshotted).
    """
    branch = f"swarm/{run_id}"
    head_proc = _git(["rev-parse", "--verify", "HEAD"], cwd=repo_root, check=False)
    head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else ""

    status = _git(["status", "--porcelain"], cwd=repo_root).stdout.strip()
    if not status and head_sha:
        _git(["branch", branch, head_sha], cwd=repo_root)
        return branch, head_sha, False

    real_index_proc = _git(
        ["rev-parse", "--path-format=absolute", "--git-path", "index"],
        cwd=repo_root,
    )
    real_index = Path(real_index_proc.stdout.strip())

    with tempfile.TemporaryDirectory(prefix="swarm-idx-") as tmpdir:
        tmp_index = Path(tmpdir) / "index"
        if real_index.is_file():
            shutil.copy2(real_index, tmp_index)
        env = _commit_env(repo_root, os.environ.copy())
        env["GIT_INDEX_FILE"] = str(tmp_index)

        _git(["add", "-A"], cwd=repo_root, env=env)
        tree_sha = _git(["write-tree"], cwd=repo_root, env=env).stdout.strip()

        commit_args = ["commit-tree", tree_sha]
        if head_sha:
            commit_args.extend(["-p", head_sha])
        commit_args.extend(["-m", f"swarm snapshot ({run_id})"])
        commit_sha = _git(commit_args, cwd=repo_root, env=env).stdout.strip()

    _git(["update-ref", f"refs/heads/{branch}", commit_sha], cwd=repo_root)
    return branch, commit_sha, True


def create_worktree(
    repo_root: Path,
    wt_path: Path,
    branch: str,
    *,
    start_point: str | None = None,
) -> Path:
    """Create an ephemeral git worktree at wt_path on `branch`.

    If start_point is provided, creates new branch `branch` from `start_point`.
    Otherwise checks out existing `branch`.
    """
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    if start_point is not None:
        _git(["worktree", "add", "-b", branch, str(wt_path), start_point], cwd=repo_root)
    else:
        _git(["worktree", "add", str(wt_path), branch], cwd=repo_root)
    return wt_path


def remove_worktree(repo_root: Path | None, wt_path: Path) -> None:
    """Force-remove an ephemeral git worktree and prune stale git metadata."""
    if repo_root and repo_root.exists():
        _git(["worktree", "remove", "--force", str(wt_path)], cwd=repo_root, check=False)
    if wt_path.exists():
        shutil.rmtree(wt_path, ignore_errors=True)
    if repo_root and repo_root.exists():
        _git(["worktree", "prune"], cwd=repo_root, check=False)


def prune_run_worktrees(repo_root: Path | None, run_id: str, worktree_paths: Sequence[str]) -> None:
    """Remove all ephemeral worktrees for run_id while preserving git branches."""
    seen: set[str] = set()
    for raw in worktree_paths:
        if not raw or raw in seen:
            continue
        seen.add(raw)
        path = Path(raw)
        # Never remove the user's actual repo root (e.g. non-git fallback mode).
        if repo_root and path.resolve() == repo_root.resolve():
            continue
        if not repo_root:
            continue
        remove_worktree(repo_root, path)

    run_wt_root = worktree_base_dir() / run_id
    if run_wt_root.is_dir():
        try:
            shutil.rmtree(run_wt_root, ignore_errors=True)
        except OSError:
            pass
