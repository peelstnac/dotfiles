"""Unit tests for swarm_cli.board (locking, mentions, cursors, waiting)."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

_SWARM_ROOT = Path(__file__).resolve().parents[1]
if str(_SWARM_ROOT) not in sys.path:
    sys.path.insert(0, str(_SWARM_ROOT))

from swarm_cli import board


class BoardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="swarm-test-board-")
        self.run_dir = Path(self.tmp.name)
        (self.run_dir / "cursors").mkdir()
        board.atomic_write_json(self.run_dir / "meta.json", {"id": "run1", "status": "running"})

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_parse_mentions_and_self_ignore(self) -> None:
        body = "Hi @Worker-A, cc @all, (@worker-b), email user@example.com, path x/@y, @worker-a again, @sender"
        mentions = board.parse_mentions(body, sender="sender")
        self.assertEqual(mentions, ["worker-a", "all", "worker-b"])

    def test_matches_agent_ignores_self_even_on_at_all(self) -> None:
        entry = board.post_message(self.run_dir, "worker-a", "@all @worker-a check this")
        self.assertNotIn("worker-a", entry["mentions"])
        self.assertIn("all", entry["mentions"])
        self.assertFalse(board.matches_agent(entry, "worker-a"))
        self.assertTrue(board.matches_agent(entry, "worker-b"))
        self.assertTrue(board.matches_agent(entry, "orchestrator"))

    def test_stale_mkdir_lock_recovery(self) -> None:
        lock_dir = self.run_dir / "board.lock"
        os.mkdir(lock_dir)
        old = time.time() - 120.0
        os.utime(lock_dir, (old, old))

        entry = board.post_message(self.run_dir, "user", "@orchestrator recovered")
        self.assertEqual(entry["seq"], 1)
        self.assertFalse(lock_dir.exists())

    def test_concurrent_post_monotonic_seq(self) -> None:
        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                for n in range(10):
                    board.post_message(self.run_dir, f"w{idx}", f"@orchestrator msg {idx}-{n}")
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        posts = board.read_posts(self.run_dir)
        self.assertEqual([p["seq"] for p in posts], list(range(1, 41)))

    def test_cursor_monotonicity_and_skipped_hint(self) -> None:
        board.post_message(self.run_dir, "user", "@w1 start")  # #1
        board.post_message(self.run_dir, "w1", "working")  # #2
        for i in range(3, 15):
            board.post_message(self.run_dir, "w2", f"chatter {i}")  # #3..#14
        board.post_message(self.run_dir, "w2", "@orchestrator ready")  # #15

        board.advance_cursor(self.run_dir, "orchestrator", 2)
        self.assertEqual(board.get_cursor(self.run_dir, "orchestrator"), 2)
        # Advancing with lower seq must not regress.
        board.advance_cursor(self.run_dir, "orchestrator", 1)
        self.assertEqual(board.get_cursor(self.run_dir, "orchestrator"), 2)

        matched, skipped, batch_max = board.unread_mentions(self.run_dir, "orchestrator")
        self.assertEqual([p["seq"] for p in matched], [15])
        self.assertEqual(len(skipped), 12)
        self.assertEqual(batch_max, 15)
        self.assertEqual(board.skipped_hint(skipped), "(12 unmentioned posts #3..#14)")

        formatted = board.format_posts(matched, skipped)
        self.assertIn("#15 [w2]", formatted)
        self.assertIn("(12 unmentioned posts #3..#14)", formatted)

    def test_wait_for_posts_blocks_until_mention_or_timeout(self) -> None:
        # Timeout when nothing arrives.
        matched, skipped, _, reason = board.wait_for_posts(
            self.run_dir, "coordinator", timeout=0.15, poll_interval=0.03
        )
        self.assertEqual(matched, [])
        self.assertEqual(skipped, [])
        self.assertEqual(reason, "timeout")

        # Background thread posts unmentioned chatter then a @coordinator ping.
        def poster() -> None:
            time.sleep(0.08)
            board.post_message(self.run_dir, "w1", "internal note")  # #1
            time.sleep(0.05)
            board.post_message(self.run_dir, "w1", "@coordinator done")  # #2

        t = threading.Thread(target=poster)
        t.start()
        matched, skipped, batch_max, reason = board.wait_for_posts(
            self.run_dir, "coordinator", timeout=2.0, poll_interval=0.03
        )
        t.join()

        self.assertEqual(reason, "matched")
        self.assertEqual([p["seq"] for p in matched], [2])
        self.assertEqual([p["seq"] for p in skipped], [1])
        self.assertEqual(batch_max, 2)

        # --any wakes on unmentioned post too.
        board.advance_cursor(self.run_dir, "coordinator", 2)
        board.post_message(self.run_dir, "w2", "unmentioned update")  # #3
        matched2, skipped2, batch_max2, reason2 = board.wait_for_posts(
            self.run_dir, "coordinator", any_post=True, timeout=1.0, poll_interval=0.03
        )
        self.assertEqual(reason2, "matched")
        self.assertEqual([p["seq"] for p in matched2], [3])
        self.assertEqual(skipped2, [])
        self.assertEqual(batch_max2, 3)


if __name__ == "__main__":
    unittest.main()
