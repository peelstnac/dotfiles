"""Comprehensive unit tests for research.index, research.query, research.cli, and bin/lab."""

from __future__ import annotations

import csv
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from research.index import cache_db_path, ensure_index, query_sql
from research.query import format_list, format_table, query_table
from research.store import (
    create_experiment,
    init_project,
    invalidate_experiment,
    list_experiments,
    update_experiment,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
LAB_BIN = REPO_ROOT / "research" / "bin" / "lab"


class IndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.root = self.tmp_path / "lab-root"
        self.cache_dir = self.tmp_path / "sqlite-cache"
        self._old_cache_dir = os.environ.get("RESEARCH_CACHE_DIR")
        os.environ["RESEARCH_CACHE_DIR"] = str(self.cache_dir)
        init_project(target_dir=self.root, link_git=False)

    def tearDown(self) -> None:
        if self._old_cache_dir is None:
            os.environ.pop("RESEARCH_CACHE_DIR", None)
        else:
            os.environ["RESEARCH_CACHE_DIR"] = self._old_cache_dir
        self._tmp.cleanup()

    def test_cache_db_path_uses_cache_dir_and_0700_perms(self) -> None:
        db_path = cache_db_path(self.root)
        self.assertEqual(db_path.parent.resolve(), self.cache_dir.resolve())
        self.assertTrue(db_path.name.endswith(".sqlite"))
        # Cache must never live under the research root itself.
        self.assertFalse(db_path.resolve().is_relative_to(self.root.resolve()))
        mode = stat.S_IMODE(self.cache_dir.stat().st_mode)
        self.assertEqual(mode, 0o700)

    def test_index_build_dynamic_columns_collisions_and_readonly_sql(self) -> None:
        create_experiment(
            self.root,
            "Baseline GSM8K",
            thread="math",
            status="done",
            tier="ablation",
            params={"method": "baseline", "lr": 1e-4, "title": "param-title-clash"},
            metrics={"gsm8k": {"acc": 0.78}, "train-loss": 0.45, "cost": 12.5},
            capture_git=False,
        )
        e2 = create_experiment(
            self.root,
            "Ours GSM8K",
            thread="math",
            status="done",
            tier="ablation",
            params={"method": "ours", "lr": 1e-4, "use_lora": True},
            metrics={"gsm8k": {"acc": 0.86}, "train-loss": 0.31},
            capture_git=False,
        )
        e3 = create_experiment(
            self.root,
            "Running Probe",
            thread="math",
            status="running",
            tier="probe",
            params={"method": "ours", "lr": 5e-5},
            capture_git=False,
        )
        update_experiment(
            self.root,
            e3["id"],
            live={"step": 200, "train-loss": 0.62, "status": "live-status-clash"},
        )

        db_path = ensure_index(self.root)
        self.assertTrue(db_path.is_file())

        # Dynamic sanitized columns without json_extract.
        cols, rows = query_sql(
            self.root,
            "SELECT method, ROUND(AVG(gsm8k_acc), 4) AS avg_acc, MIN(train_loss) "
            "FROM runs WHERE status = 'done' GROUP BY method ORDER BY method",
        )
        self.assertEqual(cols, ["method", "avg_acc", "MIN(train_loss)"])
        self.assertEqual(rows, [("baseline", 0.78, 0.45), ("ours", 0.86, 0.31)])

        # Verify collision prefixes: core collisions get p_/m_/l_, live colliding with metric gets l_.
        cols_clash, rows_clash = query_sql(
            self.root,
            "SELECT id, p_title, m_cost, l_train_loss, l_status FROM runs ORDER BY id",
        )
        self.assertEqual(
            cols_clash, ["id", "p_title", "m_cost", "l_train_loss", "l_status"]
        )
        self.assertEqual(rows_clash[0], ("EXP-001", "param-title-clash", 12.5, None, None))
        self.assertEqual(rows_clash[2], ("EXP-003", None, None, 0.62, "live-status-clash"))

        # Verify kv table contains flattened dotted keys.
        _, kv_rows = query_sql(
            self.root,
            "SELECT kind, key, num_val FROM kv WHERE exp_id = ? AND kind = 'metric' ORDER BY key",
            # Verify standard SQL without bound params via literal:
        ) if False else query_sql(
            self.root,
            f"SELECT kind, key, num_val FROM kv WHERE exp_id = '{e2['id']}' "
            "AND kind = 'metric' ORDER BY key",
        )
        self.assertEqual(
            kv_rows,
            [("metric", "gsm8k.acc", 0.86), ("metric", "train-loss", 0.31)],
        )

        # Verify read-only protection rejects writes.
        with self.assertRaises(sqlite3.OperationalError):
            query_sql(self.root, "DELETE FROM runs")

    def test_index_rebuilds_automatically_on_mtime_or_data_change(self) -> None:
        exp = create_experiment(
            self.root,
            "Initial",
            status="done",
            params={"method": "v1"},
            metrics={"acc": 0.5},
            capture_git=False,
        )
        db1 = ensure_index(self.root)
        st1 = db1.stat()
        _, r1 = query_sql(self.root, "SELECT acc FROM runs WHERE id = 'EXP-001'")
        self.assertEqual(r1, [(0.5,)])

        # Calling ensure_index again without changes must be a no-op (same inode/mtime).
        db2 = ensure_index(self.root)
        st2 = db2.stat()
        self.assertEqual(st1.st_ino, st2.st_ino)

        # Update metrics -> file mtime/content changes -> automatic atomic rebuild.
        update_experiment(self.root, exp["id"], metrics={"acc": 0.91})
        # Bump mtime explicitly to be immune to coarse filesystem timestamp resolution.
        metrics_file = Path(exp["dir"]) / "metrics.json"
        old_ns = metrics_file.stat().st_mtime_ns
        os.utime(metrics_file, ns=(old_ns + 1_000_000_000, old_ns + 1_000_000_000))

        _, r2 = query_sql(self.root, "SELECT acc FROM runs WHERE id = 'EXP-001'")
        self.assertEqual(r2, [(0.91,)])

        # Force rebuild replaces file cleanly.
        db3 = ensure_index(self.root, force=True)
        self.assertTrue(db3.is_file())


class QueryPivotTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "lab-root"
        init_project(target_dir=self.root, link_git=False)

        # Baseline: 3 seeds on gsm8k, 3 seeds on math
        for seed, acc in [(1, 0.78), (2, 0.80), (3, 0.79)]:
            create_experiment(
                self.root,
                f"Baseline gsm8k s{seed}",
                thread="reasoning",
                status="done",
                tier="ablation",
                params={"method": "baseline", "dataset": "gsm8k", "seed": seed, "lr": 1e-4},
                metrics={"acc": acc, "loss": 1.0 - acc},
                capture_git=False,
            )
        for seed, acc in [(1, 0.40), (2, 0.42), (3, 0.41)]:
            create_experiment(
                self.root,
                f"Baseline math s{seed}",
                thread="reasoning",
                status="done",
                tier="ablation",
                params={"method": "baseline", "dataset": "math", "seed": seed, "lr": 1e-4},
                metrics={"acc": acc, "loss": 1.0 - acc},
                capture_git=False,
            )

        # Ours: 2 seeds on gsm8k, 2 seeds on math (intentionally uneven n=2 vs n=3!)
        for seed, acc in [(1, 0.84), (2, 0.86)]:
            create_experiment(
                self.root,
                f"Ours gsm8k s{seed}",
                thread="reasoning",
                status="done",
                tier="claim",
                params={"method": "ours_v2", "dataset": "gsm8k", "seed": seed, "lr": 2e-4},
                metrics={"acc": acc, "loss": 1.0 - acc},
                capture_git=False,
            )
        for seed, acc in [(1, 0.48), (2, 0.50)]:
            create_experiment(
                self.root,
                f"Ours math s{seed}",
                thread="reasoning",
                status="done",
                tier="claim",
                params={"method": "ours_v2", "dataset": "math", "seed": seed, "lr": 2e-4},
                metrics={"acc": acc, "loss": 1.0 - acc},
                capture_git=False,
            )

        # Running experiment (with live telemetry)
        running = create_experiment(
            self.root,
            "Running probe",
            thread="reasoning",
            status="running",
            tier="probe",
            params={"method": "probe_x", "dataset": "gsm8k", "lr": 5e-5},
            capture_git=False,
        )
        update_experiment(self.root, running["id"], live={"step": 500, "loss": 0.35})

        # Invalidated experiment with bogus 0.99 accuracy (must be excluded by default!)
        bad = create_experiment(
            self.root,
            "Leaky eval run",
            thread="reasoning",
            status="done",
            tier="claim",
            params={"method": "ours_v2", "dataset": "gsm8k", "seed": 99},
            metrics={"acc": 0.99, "loss": 0.01},
            capture_git=False,
        )
        invalidate_experiment(
            self.root, bad["id"], reason="Test set leakage", superseded_by="EXP-007"
        )

        # Other thread experiment
        create_experiment(
            self.root,
            "Unrelated vision run",
            thread="vision",
            status="done",
            tier="probe",
            params={"method": "vit", "dataset": "imagenet"},
            metrics={"acc": 0.72},
            capture_git=False,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_flat_filtering_sorting_and_invalidated_exclusion(self) -> None:
        # Default excludes invalidated
        res = query_table(
            self.root,
            thread="reasoning",
            status="done",
            cols="id,method,dataset,acc",
            sort="-acc",
        )
        self.assertEqual(res["headers"], ["id", "method", "dataset", "acc"])
        self.assertEqual(len(res["rows"]), 10)
        self.assertEqual(res["meta"]["excluded_invalidated"], 1)
        # Highest valid acc is 0.86 (NOT the invalidated 0.99!)
        self.assertEqual(res["rows"][0][3], 0.86)
        self.assertEqual(res["rows"][-1][3], 0.40)

        # With include_invalidated=True, the 0.99 invalidated run appears first
        res_inc = query_table(
            self.root,
            thread="reasoning",
            where=["acc>0.85"],
            include_invalidated=True,
            cols="id,status,acc",
            sort="-acc",
        )
        self.assertEqual(len(res_inc["rows"]), 2)
        self.assertEqual(res_inc["rows"][0][1], "invalidated")
        self.assertEqual(res_inc["rows"][0][2], 0.99)

        # Multi-status + where numeric + limit + None sorted last
        res_multi = query_table(
            self.root,
            thread="reasoning",
            status="running,done",
            where=["dataset=gsm8k", "lr>=1e-4"],
            cols="id,status,lr,acc",
            sort="-acc",
            limit=3,
        )
        self.assertEqual(len(res_multi["rows"]), 3)
        self.assertEqual(res_multi["rows"][0][3], 0.86)

        # Missing values stay last in both ascending and descending sort
        res_none = query_table(
            self.root,
            thread="reasoning",
            status="running,done",
            where=["dataset=gsm8k"],
            cols="id,status,acc",
            sort="acc",
        )
        self.assertEqual(res_none["rows"][-1][1], "running")
        self.assertIsNone(res_none["rows"][-1][2])

    def test_pivot_mean_std_uneven_seed_warning_and_delta_vs(self) -> None:
        res = query_table(
            self.root,
            thread="reasoning",
            status="done",
            rows="method",
            cols="dataset",
            val="acc:mean_std",
            delta_vs="method=baseline",
        )
        self.assertEqual(
            res["headers"],
            ["method", "gsm8k", "Δ gsm8k", "math", "Δ math"],
        )
        self.assertEqual(len(res["rows"]), 2)

        # Must warn about uneven n (n=2 vs n=3)
        self.assertTrue(
            any("uneven" in w.lower() and "n=2" in w and "n=3" in w for w in res["warnings"]),
            f"Expected uneven-seed warning, got: {res['warnings']}",
        )

        by_method = {row[0]: row for row in res["rows"]}
        base_row = by_method["baseline"]
        ours_row = by_method["ours_v2"]

        # Baseline cells show mean ± std and (n=3), delta is —
        self.assertIn("0.790 ± 0.010", base_row[1])
        self.assertIn("n=3", base_row[1])
        self.assertEqual(base_row[2], "—")
        self.assertIn("0.410 ± 0.010", base_row[3])
        self.assertIn("n=3", base_row[3])
        self.assertEqual(base_row[4], "—")

        # Ours cells show mean ± std and (n=2), positive deltas +0.060 and +0.080
        self.assertIn("0.850 ± 0.014", ours_row[1])
        self.assertIn("n=2", ours_row[1])
        self.assertEqual(ours_row[2], "+0.060")
        self.assertIn("0.490 ± 0.014", ours_row[3])
        self.assertIn("n=2", ours_row[3])
        self.assertEqual(ours_row[4], "+0.080")

    def test_pivot_without_cols_and_multiple_aggs(self) -> None:
        res = query_table(
            self.root,
            thread="reasoning",
            status="done",
            where=["dataset=gsm8k"],
            rows="method",
            val="acc:mean,acc:max,acc:min,acc:median,acc:count",
            sort="-acc (mean)",
        )
        self.assertEqual(
            res["headers"],
            [
                "method",
                "n",
                "acc (mean)",
                "acc (max)",
                "acc (min)",
                "acc (median)",
                "acc (count)",
            ],
        )
        self.assertEqual(res["rows"][0][0], "ours_v2")
        self.assertEqual(res["rows"][0][1], 2)
        self.assertAlmostEqual(res["rows"][0][2], 0.85, places=4)
        self.assertEqual(res["rows"][0][3], 0.86)
        self.assertEqual(res["rows"][0][4], 0.84)
        self.assertEqual(res["rows"][0][6], 2)

    def test_format_table_md_csv_latex_json(self) -> None:
        res = query_table(
            self.root,
            thread="reasoning",
            status="done",
            rows="method",
            cols="dataset",
            val="acc:mean_std",
            delta_vs="method=baseline",
        )
        # Add a synthetic column/value with % to verify LaTeX escaping.
        res_pct = {
            "headers": ["method_name", "acc_%", "Δ acc_%"],
            "rows": [["ours_v2", "85.0% ± 1.4% (n=2)", "+6.0%"]],
            "warnings": res["warnings"],
            "meta": res["meta"],
        }

        md = format_table(res, "md")
        self.assertIn("| method", md)
        self.assertIn("Warning:", md)

        csv_out = format_table(res, "csv")
        parsed_csv = list(csv.reader(io.StringIO(csv_out)))
        self.assertEqual(parsed_csv[0], res["headers"])
        self.assertEqual(len(parsed_csv), 3)

        latex = format_table(res_pct, "latex")
        self.assertIn(r"\begin{tabular}", latex)
        self.assertIn(r"\toprule", latex)
        self.assertIn(r"\midrule", latex)
        self.assertIn(r"\bottomrule", latex)
        self.assertIn(r"method\_name", latex)
        self.assertIn(r"acc\_\%", latex)
        self.assertIn(r"ours\_v2", latex)
        self.assertIn(r"$\pm$", latex)
        self.assertIn(r"$\Delta$", latex)
        self.assertTrue(latex.startswith("% Warning:"))

        js = json.loads(format_table(res, "json"))
        self.assertEqual(js["headers"], res["headers"])
        self.assertEqual(len(js["warnings"]), 1)

    def test_format_list_all_views(self) -> None:
        # Add parent->child relationship for tree view
        exps = list_experiments(self.root)
        update_experiment(self.root, "EXP-007", fields={"parent": "EXP-001"})
        update_experiment(self.root, "EXP-012", fields={"parent": "EXP-001"})
        exps = list_experiments(self.root)

        out_date = format_list(exps, by="date")
        self.assertIn("## ", out_date)
        self.assertIn("EXP-001", out_date)

        out_topic = format_list(exps, by="topic")
        self.assertIn("## reasoning", out_topic)
        self.assertIn("## vision", out_topic)

        out_thread = format_list(exps, by="thread")
        self.assertEqual(out_topic, out_thread)

        out_id = format_list(exps, by="id")
        self.assertLess(out_id.index("EXP-001"), out_id.index("EXP-012"))

        out_tree = format_list(exps, by="tree")
        self.assertIn("EXP-001", out_tree)
        self.assertIn("|-- EXP-007", out_tree)
        self.assertIn("[INVALIDATED]", out_tree)

        fake_wts = [
            {"path": "/repo/main", "head": "abcdef123456", "branch": "main", "bare": False, "is_main": True, "prunable": False},
            {"path": "/repo/wt-1", "head": "123456abcdef", "branch": "feat/x", "bare": False, "is_main": False, "prunable": True},
        ]
        out_wt = format_list(exps, by="worktrees", worktrees=fake_wts)
        self.assertIn("[MAIN] /repo/main", out_wt)
        self.assertIn("[prunable] /repo/wt-1", out_wt)
        self.assertIn("feat/x", out_wt)


class EndToEndCLITests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.env_file = self.tmp / "env.json"
        self.cache_dir = self.tmp / "cache"

        # Initialize a real git repo with one commit so git provenance & worktrees work
        subprocess.run(["git", "init", "-b", "main"], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=self.repo, check=True, capture_output=True)
        (self.repo / "train.py").write_text("print('v1')\n", encoding="utf-8")
        subprocess.run(["git", "add", "train.py"], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "initial"], cwd=self.repo, check=True, capture_output=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_lab(self, *args: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["RESEARCH_ENV_FILE"] = str(self.env_file)
        env["RESEARCH_CACHE_DIR"] = str(self.cache_dir)
        env.pop("RESEARCH_ROOT", None)
        proc = subprocess.run(
            [str(LAB_BIN), *args],
            cwd=str(cwd or self.repo),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if check and proc.returncode != 0:
            self.fail(
                f"lab {' '.join(args)} failed (rc={proc.returncode})\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        return proc

    def test_full_cli_workflow_via_bin_lab(self) -> None:
        self.assertTrue(os.access(LAB_BIN, os.X_OK), "research/bin/lab must be executable")

        # 1. init
        res_init = self._run_lab("init")
        self.assertIn("Initialized lab research root:", res_init.stdout)

        # 2. env set & show
        self._run_lab(
            "env", "set", "compute",
            "--status", "LOCKED",
            "--skill", "slurm-gpu",
            "--cost-gate", "> 2 GPU-hours",
            "--environment", "cluster-a",
        )
        res_env = self._run_lab("env")
        self.assertIn("slurm-gpu", res_env.stdout)
        self.assertIn("LOCKED", res_env.stdout)
        self.assertIn("> 2 GPU-hours", res_env.stdout)

        res_env_show = self._run_lab("env", "show")
        self.assertIn("cluster-a", res_env_show.stdout)

        # 3. decide + --supersede
        res_dec = self._run_lab("decide", "eval", "Use", "5-shot", "exact", "match")
        self.assertIn("[eval] Use 5-shot exact match", res_dec.stdout)
        res_dec2 = self._run_lab(
            "decide", "eval", "--supersede", "5-shot", "Use 8-shot exact match"
        )
        self.assertIn("[eval] Use 8-shot exact match", res_dec2.stdout)
        decisions_text = (self.repo / ".git" / "research" / "decisions.md").read_text(encoding="utf-8")
        self.assertIn("[SUPERSEDED]", decisions_text)
        self.assertIn("Use 8-shot exact match", decisions_text)

        # 4. new experiments (including --host and --output-dir)
        self._run_lab(
            "new", "Baseline s1",
            "--thread", "cot",
            "--status", "done",
            "--tier", "ablation",
            "--decision-rule", "Establish reference score",
            "--cost", "0.5 GPU-h",
            "--host", "vllab16",
            "--output-dir", "vllab16:/var/tmp/freeman/exp1",
            "--assumption", "5-shot prompt fixed",
            "--tag", "baseline",
            "--param", "method=base",
            "--param", "dataset=gsm8k",
            "--param", "seed=1",
            "--metric", "acc=0.78",
            "--notes", "Baseline seed 1 notes",
        )
        self._run_lab(
            "new", "Baseline s2",
            "--thread", "cot",
            "--status", "done",
            "--tier", "ablation",
            "--param", "method=base",
            "--param", "dataset=gsm8k",
            "--param", "seed=2",
            "--metric", "acc=0.80",
        )
        self._run_lab(
            "new", "Ours s1",
            "--thread", "cot",
            "--parent", "1",
            "--status", "running",
            "--tier", "claim",
            "--param", "method=ours",
            "--param", "dataset=gsm8k",
            "--param", "seed=1",
        )

        # 5. log with metrics-file, live, append-notes, capture-patch
        metrics_json = self.tmp / "m.json"
        metrics_json.write_text(json.dumps({"acc": 0.87, "f1": 0.88}), encoding="utf-8")
        (self.repo / "train.py").write_text("print('v2')\n", encoding="utf-8")

        self._run_lab(
            "log", "3",
            "--status", "done",
            "--verdict", "supports",
            "--takeaway", "Clear +8pp gain over baseline",
            "--host", "vllab15",
            "--output-dir", "vllab15:/ssd2/freeman/exp3",
            "--metrics-file", str(metrics_json),
            "--live", "step=1000",
            "--notes", "First note",
            "--capture-patch",
        )
        self._run_lab("log", "EXP-003", "--notes", "Second note", "--append-notes")

        # 6. show (text and --json)
        res_show = self._run_lab("show", "3")
        self.assertIn("EXP-003: Ours s1", res_show.stdout)
        self.assertIn("vllab15", res_show.stdout)
        self.assertIn("vllab15:/ssd2/freeman/exp3", res_show.stdout)
        self.assertIn("First note", res_show.stdout)
        self.assertIn("Second note", res_show.stdout)
        self.assertIn("git.patch", res_show.stdout)

        res_show_json = self._run_lab("show", "EXP-003", "--json")
        exp3 = json.loads(res_show_json.stdout)
        self.assertEqual(exp3["host"], "vllab15")
        self.assertEqual(exp3["output_dir"], "vllab15:/ssd2/freeman/exp3")
        self.assertEqual(exp3["metrics"]["acc"], 0.87)
        self.assertEqual(exp3["live"]["step"], 1000)
        self.assertTrue(exp3["has_patch"])

        # 7. invalidate a bad 4th run
        self._run_lab(
            "new", "Bad leaky run",
            "--thread", "cot",
            "--parent", "EXP-001",
            "--status", "done",
            "--param", "method=ours",
            "--param", "dataset=gsm8k",
            "--metric", "acc=0.99",
        )
        self._run_lab("invalidate", "4", "--reason", "Buggy eval split", "--superseded-by", "3")

        # 8. ls across all 6 view modes
        for mode in ("date", "topic", "thread", "id", "tree", "worktrees"):
            res_ls = self._run_lab("ls", "--by", mode)
            self.assertIn("EXP-001", res_ls.stdout, f"EXP-001 missing in ls --by {mode}")
            self.assertNotIn("EXP-004", res_ls.stdout, f"Invalidated EXP-004 leaked in ls --by {mode}")

        res_ls_tree_inc = self._run_lab("ls", "--by", "tree", "--include-invalidated")
        self.assertIn("[INVALIDATED]", res_ls_tree_inc.stdout)
        self.assertIn("EXP-004", res_ls_tree_inc.stdout)

        # 9. table (flat with --sort -acc, pivot with uneven n warning + --delta-vs, latex, json)
        res_flat = self._run_lab("table", "--cols", "id,method,acc", "--sort", "-acc")
        self.assertIn("EXP-003", res_flat.stdout)
        self.assertNotIn("EXP-004", res_flat.stdout)

        res_piv = self._run_lab(
            "table",
            "--rows", "method",
            "--cols", "dataset",
            "--val", "acc:mean_std",
            "--delta-vs", "method=base",
            "--format", "md",
        )
        self.assertIn("+0.080", res_piv.stdout)
        self.assertIn("Warning:", res_piv.stdout)

        res_tex = self._run_lab(
            "table",
            "--rows", "method",
            "--cols", "dataset",
            "--val", "acc:mean_std",
            "--delta-vs", "method=base",
            "--format", "latex",
        )
        self.assertIn(r"\toprule", res_tex.stdout)
        self.assertIn(r"$\Delta$", res_tex.stdout)

        # 10. sql (including host & output_dir columns on both runs and experiments)
        res_sql = self._run_lab(
            "sql",
            "SELECT method, ROUND(AVG(acc), 3) AS avg_acc FROM runs "
            "WHERE status='done' GROUP BY method ORDER BY avg_acc DESC",
            "--format", "json",
        )
        sql_data = json.loads(res_sql.stdout)
        self.assertEqual(sql_data["headers"], ["method", "avg_acc"])
        self.assertEqual(sql_data["rows"], [["ours", 0.87], ["base", 0.79]])

        res_sql_out = self._run_lab(
            "sql",
            "SELECT id, host, output_dir FROM runs WHERE id IN ('EXP-001', 'EXP-003') ORDER BY id",
            "--format", "json",
        )
        out_data = json.loads(res_sql_out.stdout)
        self.assertEqual(
            out_data["rows"],
            [
                ["EXP-001", "vllab16", "vllab16:/var/tmp/freeman/exp1"],
                ["EXP-003", "vllab15", "vllab15:/ssd2/freeman/exp3"],
            ],
        )

        # 11. brief & review-context
        res_brief = self._run_lab("brief")
        self.assertIn("Research Brief", res_brief.stdout)
        self.assertIn("slurm-gpu", res_brief.stdout)

        res_rev = self._run_lab("review-context", "3")
        self.assertIn("EXP-003", res_rev.stdout)
        self.assertIn("EXP-001", res_rev.stdout)
        self.assertIn("train.py", res_rev.stdout)

    def test_global_root_flag_before_and_after_subcommand(self) -> None:
        ext_root = self.tmp / "external-lab"
        self._run_lab("--root", str(ext_root), "init", "--no-git-link")
        self._run_lab("new", "External Run", "--root", str(ext_root), "--metric", "acc=0.5")

        r_before = self._run_lab("--root", str(ext_root), "ls", "--by", "id")
        r_after = self._run_lab("ls", "--by", "id", "--root", str(ext_root))
        self.assertIn("External Run", r_before.stdout)
        self.assertEqual(r_before.stdout, r_after.stdout)

    def test_cli_reports_errors_cleanly(self) -> None:
        empty_dir = self.tmp / "uninit"
        empty_dir.mkdir()
        proc = self._run_lab("--root", str(empty_dir), "ls", check=False)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("not initialized", proc.stderr.lower())

    def test_cli_ls_worktrees_marks_prunable(self) -> None:
        self._run_lab("init")
        wt_dir = self.tmp / "wt-prunable"
        subprocess.run(
            ["git", "worktree", "add", "-b", "feat/gone", str(wt_dir)],
            cwd=self.repo,
            check=True,
            capture_output=True,
        )
        # Simulate cross-host/deleted worktree directory -> git marks it prunable
        for child in wt_dir.iterdir():
            if child.is_dir():
                for sub in child.rglob("*"):
                    if sub.is_file():
                        sub.unlink()
                child.rmdir()
            else:
                child.unlink()
        wt_dir.rmdir()

        res_wt = self._run_lab("ls", "--by", "worktrees")
        self.assertIn("[MAIN]", res_wt.stdout)
        self.assertIn("[prunable]", res_wt.stdout)
        self.assertIn("feat/gone", res_wt.stdout)


if __name__ == "__main__":
    unittest.main()
