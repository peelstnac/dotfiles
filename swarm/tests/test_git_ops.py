"""Unit tests for swarm_cli.git_ops (dirty-tree snapshot non-mutation & worktrees)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

_SWARM_ROOT = Path(__file__).resolve().parents[1]
if str(_SWARM_ROOT) not in sys.path:
    sys.path.insert(0, str(_SWARM_ROOT))

from swarm_cli import git_ops


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        text=True,
        capture_output=True,
        check=True,
    )
    return proc.stdout


class GitOpsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="swarm-test-git-")
        self.base = Path(self.tmp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.wt_dir = self.base / "worktrees"
        self._old_wt_env = os.environ.get("SWARM_WORKTREE_DIR")
        os.environ["SWARM_WORKTREE_DIR"] = str(self.wt_dir)

        _git(self.repo, "init")
        _git(self.repo, "config", "user.name", "Test User")
        _git(self.repo, "config", "user.email", "test@example.com")
        (self.repo / ".gitignore").write_text("*.ignored\n", encoding="utf-8")
        (self.repo / "a.txt").write_text("a-v1\n", encoding="utf-8")
        (self.repo / "b.txt").write_text("b-v1\n", encoding="utf-8")
        (self.repo / "c.txt").write_text("c-v1\n", encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "initial")

    def tearDown(self) -> None:
        if self._old_wt_env is None:
            os.environ.pop("SWARM_WORKTREE_DIR", None)
        else:
            os.environ["SWARM_WORKTREE_DIR"] = self._old_wt_env
        self.tmp.cleanup()

    def test_clean_repo_branches_directly_from_head(self) -> None:
        head = _git(self.repo, "rev-parse", "HEAD").strip()
        branch, sha, snapshotted = git_ops.snapshot_branch(self.repo, "clean1")
        self.assertEqual(branch, "swarm/clean1")
        self.assertEqual(sha, head)
        self.assertFalse(snapshotted)
        self.assertEqual(_git(self.repo, "rev-parse", "swarm/clean1").strip(), head)

    def test_dirty_tree_and_untracked_snapshot_does_not_mutate_user_state(self) -> None:
        # Create an existing stash to confirm stash list stays untouched.
        (self.repo / "a.txt").write_text("stashed-val\n", encoding="utf-8")
        _git(self.repo, "stash", "push", "-m", "user-stash")

        # Create mixed dirty state: unstaged mod, staged+unstaged mod, deletion, untracked, ignored.
        (self.repo / "a.txt").write_text("a-unstaged\n", encoding="utf-8")
        (self.repo / "b.txt").write_text("b-staged\n", encoding="utf-8")
        _git(self.repo, "add", "b.txt")
        (self.repo / "b.txt").write_text("b-working-latest\n", encoding="utf-8")
        (self.repo / "c.txt").unlink()
        (self.repo / "untracked.txt").write_text("brand-new\n", encoding="utf-8")
        (self.repo / "secret.ignored").write_text("do-not-snapshot\n", encoding="utf-8")

        head_before = _git(self.repo, "rev-parse", "HEAD")
        status_before = _git(self.repo, "status", "--porcelain")
        diff_before = _git(self.repo, "diff")
        cached_before = _git(self.repo, "diff", "--cached")
        stash_before = _git(self.repo, "stash", "list")
        index_path = Path(_git(self.repo, "rev-parse", "--path-format=absolute", "--git-path", "index").strip())
        index_hash_before = hashlib.sha256(index_path.read_bytes()).hexdigest()

        branch, sha, snapshotted = git_ops.snapshot_branch(self.repo, "dirty1")
        self.assertTrue(snapshotted)
        self.assertEqual(branch, "swarm/dirty1")
        self.assertNotEqual(sha, head_before.strip())
        self.assertEqual(_git(self.repo, "rev-parse", f"{branch}^").strip(), head_before.strip())

        # Verify zero mutation of user working tree, real index, HEAD, or stash list.
        self.assertEqual(_git(self.repo, "rev-parse", "HEAD"), head_before)
        self.assertEqual(_git(self.repo, "status", "--porcelain"), status_before)
        self.assertEqual(_git(self.repo, "diff"), diff_before)
        self.assertEqual(_git(self.repo, "diff", "--cached"), cached_before)
        self.assertEqual(_git(self.repo, "stash", "list"), stash_before)
        self.assertEqual(hashlib.sha256(index_path.read_bytes()).hexdigest(), index_hash_before)

        # Verify worktree on swarm/dirty1 has exact snapshotted state (and excludes ignored files).
        wt = git_ops.create_worktree(self.repo, git_ops.agent_worktree_path("dirty1", "orchestrator"), branch)
        self.assertEqual((wt / "a.txt").read_text(encoding="utf-8"), "a-unstaged\n")
        self.assertEqual((wt / "b.txt").read_text(encoding="utf-8"), "b-working-latest\n")
        self.assertFalse((wt / "c.txt").exists())
        self.assertEqual((wt / "untracked.txt").read_text(encoding="utf-8"), "brand-new\n")
        self.assertFalse((wt / "secret.ignored").exists())

        # Branch a write worker from swarm/dirty1 and verify pruning keeps branch.
        w_wt = git_ops.create_worktree(
            self.repo,
            git_ops.agent_worktree_path("dirty1", "w1"),
            "swarm/dirty1-w1",
            start_point=branch,
        )
        (w_wt / "worker.txt").write_text("from-worker\n", encoding="utf-8")
        _git(w_wt, "add", "worker.txt")
        _git(w_wt, "commit", "-m", "worker commit")

        git_ops.prune_run_worktrees(self.repo, "dirty1", [str(wt), str(w_wt)])
        self.assertFalse(wt.exists())
        self.assertFalse(w_wt.exists())
        # Branches must remain preserved in git.
        self.assertEqual(_git(self.repo, "rev-parse", branch).strip(), sha)
        self.assertTrue(_git(self.repo, "rev-parse", "swarm/dirty1-w1").strip())

    def test_snapshot_works_inside_secondary_worktree(self) -> None:
        sec_wt = self.base / "secondary-wt"
        _git(self.repo, "worktree", "add", "-b", "feature", str(sec_wt), "HEAD")
        (sec_wt / "wt_new.txt").write_text("inside-wt\n", encoding="utf-8")

        common = git_ops.git_common_dir(sec_wt)
        self.assertEqual(common.resolve(), (self.repo / ".git").resolve())

        branch, _, snapshotted = git_ops.snapshot_branch(sec_wt, "from-wt")
        self.assertTrue(snapshotted)
        files = _git(sec_wt, "ls-tree", "-r", "--name-only", branch).splitlines()
        self.assertIn("wt_new.txt", files)

    def test_non_git_state_root_uses_xdg_fallback(self) -> None:
        non_git = self.base / "plain-dir"
        non_git.mkdir()
        xdg = self.base / "xdg-state"
        old_xdg = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = str(xdg)
        try:
            self.assertIsNone(git_ops.git_common_dir(non_git))
            self.assertEqual(git_ops.swarm_state_root(non_git), xdg / "swarm")
        finally:
            if old_xdg is None:
                os.environ.pop("XDG_STATE_HOME", None)
            else:
                os.environ["XDG_STATE_HOME"] = old_xdg


if __name__ == "__main__":
    unittest.main()
