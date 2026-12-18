"""Unit tests for `research.store` and `research.brief`."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import unittest
from unittest import mock

from research import brief, store


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop("GIT_DIR", None)
    env.pop("GIT_WORK_TREE", None)
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
    )
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed:\n{res.stdout}\n{res.stderr}")
    return res


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    (repo_dir / "model.py").write_text("def forward(x):\n    return x\n", encoding="utf-8")
    (repo_dir / "eval").mkdir(parents=True, exist_ok=True)
    (repo_dir / "eval" / "gsm8k_eval.py").write_text("def score(pred, ref):\n    return pred == ref\n", encoding="utf-8")
    (repo_dir / "data").mkdir(parents=True, exist_ok=True)
    (repo_dir / "data" / "splits.json").write_text('{"test": [1, 2, 3]}\n', encoding="utf-8")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "Initial commit")


class HelperTests(unittest.TestCase):
    def test_utc_now_iso_z(self) -> None:
        ts = store.utc_now()
        self.assertRegex(ts, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

    def test_normalize_exp_id(self) -> None:
        self.assertEqual(store.normalize_exp_id("42"), "EXP-042")
        self.assertEqual(store.normalize_exp_id("exp-42"), "EXP-042")
        self.assertEqual(store.normalize_exp_id("EXP_7"), "EXP-007")
        self.assertEqual(store.normalize_exp_id("exp003"), "EXP-003")
        self.assertEqual(store.normalize_exp_id("EXP-042"), "EXP-042")
        self.assertEqual(store.normalize_exp_id("1005"), "EXP-1005")
        self.assertEqual(store.normalize_exp_id("legacy-baseline-v1"), "legacy-baseline-v1")
        self.assertEqual(store.normalize_exp_id("  "), "")

    def test_flatten_dict(self) -> None:
        nested = {
            "lr": 1e-4,
            "gsm8k": {"acc": 0.81, "sub": {"exact": 0.79}},
            "empty": {},
            "tags": ["a", "b"],
        }
        self.assertEqual(
            store.flatten_dict(nested),
            {
                "lr": 1e-4,
                "gsm8k.acc": 0.81,
                "gsm8k.sub.exact": 0.79,
                "tags": ["a", "b"],
            },
        )
        self.assertEqual(store.flatten_dict({"x": 1}, prefix="p"), {"p.x": 1})

    def test_parse_kv_value(self) -> None:
        self.assertIs(store.parse_kv_value("true"), True)
        self.assertIs(store.parse_kv_value("True"), True)
        self.assertIs(store.parse_kv_value("false"), False)
        self.assertIs(store.parse_kv_value("False"), False)
        self.assertIsNone(store.parse_kv_value("null"))
        self.assertIsNone(store.parse_kv_value("None"))
        self.assertEqual(store.parse_kv_value("42"), 42)
        self.assertEqual(store.parse_kv_value("-7"), -7)
        self.assertEqual(store.parse_kv_value("+9"), 9)
        self.assertAlmostEqual(store.parse_kv_value("3.14"), 3.14)
        self.assertAlmostEqual(store.parse_kv_value("1e-4"), 1e-4)
        self.assertAlmostEqual(store.parse_kv_value(".5"), 0.5)
        self.assertEqual(store.parse_kv_value("[1, 2, 3]"), [1, 2, 3])
        self.assertEqual(store.parse_kv_value('{"a": 1}'), {"a": 1})
        self.assertEqual(store.parse_kv_value('"42"'), "42")
        self.assertEqual(store.parse_kv_value("cosine"), "cosine")
        self.assertEqual(store.parse_kv_value("Infinity"), "Infinity")
        self.assertEqual(store.parse_kv_value("NaN"), "NaN")
        self.assertEqual(store.parse_kv_value(""), "")

    def test_atomic_write_leaves_no_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "sub" / "data.json"
            store.atomic_write_json(target, {"a": 1, "b": "ok"})
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"a": 1, "b": "ok"})
            store.atomic_write_text(target, "replaced\n")
            self.assertEqual(target.read_text(encoding="utf-8"), "replaced\n")
            entries = list(target.parent.iterdir())
            self.assertEqual(entries, [target])


class MultiWorktreeAndResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self.env_patch.start()
        os.environ.pop("RESEARCH_ROOT", None)

    def tearDown(self) -> None:
        self.env_patch.stop()
        self._tmp.cleanup()

    def test_multi_worktree_shared_root_and_clean_git_status(self) -> None:
        main_repo = self.base / "repo"
        _init_git_repo(main_repo)

        wt1 = self.base / "wt-1"
        wt2 = self.base / "wt-2"
        wt3 = self.base / "wt-3"
        _git(main_repo, "worktree", "add", "-b", "feat-1", str(wt1))
        _git(main_repo, "worktree", "add", "-b", "feat-2", str(wt2))
        _git(main_repo, "worktree", "add", "-b", "feat-3", str(wt3))

        # Initialize from inside linked worktree wt2
        root = store.init_project(cwd=wt2)
        expected_root = (main_repo / ".git" / "research").resolve()
        self.assertEqual(root, expected_root)
        self.assertTrue(store.is_initialized(root))
        self.assertTrue((root / "charter.md").is_file())
        self.assertTrue((root / "decisions.md").is_file())
        self.assertTrue((root / "experiments").is_dir())
        self.assertTrue((root / "extractors").is_dir())

        # Verify idempotence does not overwrite user edits
        custom_charter = "# Charter\nCustom objective\n"
        store.atomic_write_text(root / "charter.md", custom_charter)
        store.init_project(cwd=main_repo)
        self.assertEqual((root / "charter.md").read_text(encoding="utf-8"), custom_charter)

        # Every worktree (including nested subdirs) resolves the exact same root
        for loc in [main_repo, wt1, wt2, wt3, wt3 / "eval"]:
            self.assertEqual(store.resolve_root(cwd=loc), expected_root)
            info = store.find_git_info(loc)
            self.assertTrue(info["in_git"])
            self.assertFalse(info["dirty"], f"Expected clean git status in {loc}")

        # Creating an experiment leaves git status clean everywhere
        exp = store.create_experiment(root, "Probe in wt1", cwd=wt1)
        self.assertEqual(exp["branch"], "feat-1")
        self.assertEqual(exp["worktree"], str(wt1.resolve()))
        self.assertFalse(exp["git_dirty"])
        for loc in [main_repo, wt1, wt2, wt3]:
            self.assertFalse(store.find_git_info(loc)["dirty"])

        # list_git_worktrees parses all 4 worktrees cleanly
        wts = store.list_git_worktrees(wt2)
        self.assertEqual(len(wts), 4)
        self.assertTrue(wts[0]["is_main"])
        self.assertEqual(wts[0]["path"], str(main_repo.resolve()))
        self.assertEqual(wts[0]["branch"], "main")
        linked_branches = {w["branch"] for w in wts[1:]}
        self.assertEqual(linked_branches, {"feat-1", "feat-2", "feat-3"})
        self.assertTrue(all(not w["is_main"] for w in wts[1:]))

    def test_external_dir_linking_via_research_link(self) -> None:
        main_repo = self.base / "repo"
        _init_git_repo(main_repo)
        wt1 = self.base / "wt-1"
        _git(main_repo, "worktree", "add", "-b", "exp-branch", str(wt1))

        external = self.base / "shared-nfs-ledger"
        root = store.init_project(cwd=wt1, target_dir=external, link_git=True)
        self.assertEqual(root, external.resolve())

        link_file = main_repo / ".git" / "research.link"
        self.assertTrue(link_file.is_file())
        self.assertEqual(link_file.read_text(encoding="utf-8").strip(), str(external.resolve()))

        # Both main and linked worktree now resolve to external dir
        self.assertEqual(store.resolve_root(cwd=main_repo), external.resolve())
        self.assertEqual(store.resolve_root(cwd=wt1), external.resolve())
        self.assertFalse(store.find_git_info(main_repo)["dirty"])

        # link_git=False does not overwrite existing link
        other = self.base / "unlinked-dir"
        store.init_project(cwd=main_repo, target_dir=other, link_git=False)
        self.assertEqual(store.resolve_root(cwd=main_repo), external.resolve())

    def test_resolve_root_precedence_and_non_git_fallback(self) -> None:
        plain = self.base / "non-git" / "nested"
        plain.mkdir(parents=True)
        self.assertEqual(store.resolve_root(cwd=plain), (plain / ".research").resolve())

        # Upward .research/ directory discovery
        dot_research = self.base / "non-git" / ".research"
        dot_research.mkdir()
        self.assertEqual(store.resolve_root(cwd=plain), dot_research.resolve())

        # .research-root marker (relative path resolved relative to marker parent)
        custom_target = self.base / "linked-target"
        (plain / ".research-root").write_text("../../linked-target\n", encoding="utf-8")
        self.assertEqual(store.resolve_root(cwd=plain), custom_target.resolve())

        # RESEARCH_ROOT env overrides .research-root
        env_target = self.base / "env-root"
        with mock.patch.dict(os.environ, {"RESEARCH_ROOT": str(env_target)}):
            self.assertEqual(store.resolve_root(cwd=plain), env_target.resolve())
            # Explicit arg overrides RESEARCH_ROOT
            explicit_target = self.base / "explicit-root"
            self.assertEqual(
                store.resolve_root(cwd=plain, explicit=explicit_target),
                explicit_target.resolve(),
            )


class StoreCrudBrownfieldAndEnvTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.root = store.init_project(cwd=self.base, target_dir=self.base / "ledger", link_git=False)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_brownfield_partial_exp_json_and_legacy_stub(self) -> None:
        # Minimal brownfield exp.json with only id and title + extra key
        bf_dir = self.root / "experiments" / "EXP-010"
        bf_dir.mkdir(parents=True)
        (bf_dir / "exp.json").write_text(
            json.dumps({"id": "EXP-010", "title": "Minimal brownfield", "custom_note": "keep-me"}),
            encoding="utf-8",
        )
        (bf_dir / "curves.jsonl").write_text('{"step": 1, "loss": 1.2}\n', encoding="utf-8")
        (bf_dir / "samples.jsonl").write_text('{"input": "q", "output": "a"}\n', encoding="utf-8")
        (bf_dir / "table.csv").write_text("k,v\na,1\n", encoding="utf-8")
        (bf_dir / "artifacts" / "sub").mkdir(parents=True)
        (bf_dir / "artifacts" / "plot.svg").write_text("<svg/>", encoding="utf-8")
        (bf_dir / "artifacts" / "sub" / "img.png").write_bytes(b"PNG")

        loaded = store.load_experiment(self.root, "10")
        self.assertEqual(loaded["id"], "EXP-010")
        self.assertEqual(loaded["title"], "Minimal brownfield")
        self.assertEqual(loaded["custom_note"], "keep-me")
        self.assertEqual(loaded["status"], "idea")
        self.assertEqual(loaded["output_dir"], "")
        self.assertEqual(loaded["params"], {})
        self.assertEqual(loaded["metrics"], {})
        self.assertEqual(loaded["live"], {})
        self.assertTrue(loaded["has_curves"])
        self.assertTrue(loaded["has_samples"])
        self.assertTrue(loaded["has_table"])
        self.assertFalse(loaded["has_notes"])
        self.assertFalse(loaded["has_patch"])
        self.assertEqual(loaded["artifacts"], ["plot.svg", "sub/img.png"])
        self.assertEqual(loaded["dir"], str(bf_dir.resolve()))

        # Legacy stub via create_experiment
        legacy = store.create_experiment(
            self.root,
            "Prior W&B baseline",
            status="legacy",
            thread="reasoning",
            legacy_source="wandb://org/proj/run-99",
            metrics={"gsm8k": {"acc": 0.71}},
            capture_git=False,
        )
        self.assertEqual(legacy["id"], "EXP-011")
        self.assertEqual(legacy["status"], "legacy")
        self.assertEqual(legacy["legacy_source"], "wandb://org/proj/run-99")
        self.assertEqual(legacy["metrics"], {"gsm8k": {"acc": 0.71}})

        # Custom non-numeric ID directory sorts cleanly after numeric EXP IDs
        custom_dir = self.root / "experiments" / "baseline-v0"
        custom_dir.mkdir(parents=True)
        (custom_dir / "exp.json").write_text(
            json.dumps({"id": "baseline-v0", "title": "Custom ID run"}),
            encoding="utf-8",
        )
        exp_1000_dir = self.root / "experiments" / "EXP-1000"
        exp_1000_dir.mkdir(parents=True)
        (exp_1000_dir / "exp.json").write_text(
            json.dumps({"id": "EXP-1000", "title": "Four-digit ID"}),
            encoding="utf-8",
        )

        ids = [e["id"] for e in store.list_experiments(self.root)]
        self.assertEqual(ids, ["EXP-010", "EXP-011", "EXP-1000", "baseline-v0"])

        # Missing & path traversal IDs raise FileNotFoundError
        with self.assertRaises(FileNotFoundError):
            store.load_experiment(self.root, "EXP-999")
        with self.assertRaises(FileNotFoundError):
            store.load_experiment(self.root, "../charter.md")

    def test_atomic_id_allocation_concurrent_threads_and_overflow(self) -> None:
        def worker(i: int) -> str:
            exp = store.create_experiment(
                self.root,
                f"Concurrent run {i}",
                status="running",
                capture_git=False,
            )
            return exp["id"]

        count = 16
        with ThreadPoolExecutor(max_workers=8) as pool:
            ids = list(pool.map(worker, range(count)))

        self.assertEqual(len(set(ids)), count)
        self.assertEqual(sorted(ids), [f"EXP-{i:03d}" for i in range(1, count + 1)])

        # Verify EXP-999 -> EXP-1000 formatting
        (self.root / "experiments" / "EXP-999").mkdir()
        next_id, next_dir = store.allocate_exp_id(self.root)
        self.assertEqual(next_id, "EXP-1000")
        self.assertTrue(next_dir.is_dir())

    def test_update_invalidate_decisions_and_git_patch(self) -> None:
        repo = self.base / "repo"
        _init_git_repo(repo)
        exp = store.create_experiment(
            self.root,
            "Ablation LR",
            thread="opt",
            status="idea",
            tier="probe",
            params={"lr": 1e-4, "model": {"layers": 12}},
            metrics={"gsm8k": {"acc": 0.70}},
            notes="Initial hypothesis",
            cwd=repo,
        )
        # Non-rigid status transition: idea -> done directly, merge nested dicts, append notes
        (repo / "model.py").write_text("def forward(x):\n    return x * 2\n", encoding="utf-8")
        updated = store.update_experiment(
            self.root,
            exp["id"],
            fields={"status": "done", "verdict": "supports", "takeaway": "+4% on gsm8k"},
            params={"model": {"dropout": 0.1}},
            metrics={"gsm8k": {"f1": 0.72}},
            live={"step": 1000, "loss": 0.31},
            notes="Follow-up observation",
            append_notes=True,
            capture_git_patch=True,
            cwd=repo,
        )
        self.assertEqual(updated["status"], "done")
        self.assertEqual(updated["verdict"], "supports")
        self.assertEqual(updated["params"], {"lr": 1e-4, "model": {"layers": 12, "dropout": 0.1}})
        self.assertEqual(updated["metrics"], {"gsm8k": {"acc": 0.70, "f1": 0.72}})
        self.assertEqual(updated["live"], {"step": 1000, "loss": 0.31})
        self.assertTrue(updated["has_notes"])
        self.assertTrue(updated["has_patch"])
        notes_text = (Path(updated["dir"]) / "notes.md").read_text(encoding="utf-8")
        self.assertIn("Initial hypothesis", notes_text)
        self.assertIn("Follow-up observation", notes_text)
        patch_text = (Path(updated["dir"]) / "git.patch").read_text(encoding="utf-8")
        self.assertIn("return x * 2", patch_text)

        # Invalidate
        inv = store.invalidate_experiment(
            self.root,
            "1",
            reason="Prompt leakage in eval split",
            superseded_by="exp-2",
        )
        self.assertEqual(inv["status"], "invalidated")
        self.assertEqual(inv["invalidated_reason"], "Prompt leakage in eval split")
        self.assertEqual(inv["superseded_by"], "EXP-002")

        # Append decision and supersede only matching active lines in same scope
        line = store.append_decision(self.root, "eval", "Use exact-match with temperature=0")
        self.assertRegex(
            line,
            r"^- \[\d{4}-\d{2}-\d{2}\] \[eval\] Use exact-match with temperature=0$",
        )
        store.append_decision(self.root, "data", "Keep temperature=0 synthetic filter")
        store.append_decision(self.root, "eval", "Pin benchmark split v1")
        # Already superseded line should not be double-prefixed
        store.append_decision(self.root, "eval", "[SUPERSEDED] Old temperature=0 draft")

        new_line = store.append_decision(
            self.root,
            "eval",
            "Use exact-match with temperature=0.2 (majority@8)",
            supersede="temperature=0",
        )
        dec_lines = (self.root / "decisions.md").read_text(encoding="utf-8").splitlines()
        self.assertIn(new_line, dec_lines)
        # Matching active eval line got prefixed with [SUPERSEDED]
        expected_superseded = f"- [SUPERSEDED] {line[2:]}"
        self.assertIn(expected_superseded, dec_lines)
        self.assertNotIn(line, dec_lines)
        # Different scope [data] with same substring was untouched
        data_matches = [l for l in dec_lines if "Keep temperature=0 synthetic filter" in l]
        self.assertEqual(len(data_matches), 1)
        self.assertNotIn("[SUPERSEDED]", data_matches[0])
        # Non-matching same-scope line was untouched
        pin_matches = [l for l in dec_lines if "Pin benchmark split v1" in l]
        self.assertEqual(len(pin_matches), 1)
        self.assertNotIn("[SUPERSEDED]", pin_matches[0])
        # Already superseded line was not double-tagged
        old_matches = [l for l in dec_lines if "Old temperature=0 draft" in l]
        self.assertEqual(len(old_matches), 1)
        self.assertEqual(old_matches[0].count("[SUPERSEDED]"), 1)

    def test_host_override_and_output_dir(self) -> None:
        default_exp = store.create_experiment(
            self.root,
            "Local host run",
            capture_git=False,
        )
        self.assertEqual(default_exp["host"], socket.gethostname())
        self.assertEqual(default_exp["output_dir"], "")

        remote_exp = store.create_experiment(
            self.root,
            "Remote GPU run",
            status="running",
            host="vllab16",
            output_dir="vllab16:/var/tmp/freeman/exp42",
            capture_git=False,
        )
        self.assertEqual(remote_exp["host"], "vllab16")
        self.assertEqual(remote_exp["output_dir"], "vllab16:/var/tmp/freeman/exp42")

        updated = store.update_experiment(
            self.root,
            remote_exp["id"],
            fields={
                "host": "vllab11",
                "output_dir": "vllab11:/ssd2/freeman/exp42",
            },
        )
        self.assertEqual(updated["host"], "vllab11")
        self.assertEqual(updated["output_dir"], "vllab11:/ssd2/freeman/exp42")

    def test_env_config_load_save_and_set_capability(self) -> None:
        env_file = self.base / "cfg" / "env.json"
        with mock.patch.dict(os.environ, {"RESEARCH_ENV_FILE": str(env_file)}):
            self.assertEqual(store.default_env_path(), env_file)
            p, data = store.load_env_config()
            self.assertEqual(p, env_file)
            self.assertEqual(data["capabilities"], {})

            p2, updated = store.set_env_capability(
                "compute",
                status="LOCKED",
                skill="demo-slurm",
                cost_gate="> 2 GPU-hours",
                environment="h100-cluster",
            )
            self.assertEqual(p2, env_file)
            self.assertEqual(updated["environment"], "h100-cluster")
            self.assertEqual(updated["capabilities"]["compute"]["status"], "LOCKED")
            self.assertEqual(updated["capabilities"]["compute"]["skill"], "demo-slurm")
            self.assertEqual(updated["capabilities"]["compute"]["cost_gate"], "> 2 GPU-hours")

            # Partial update preserves previously set keys
            _, updated2 = store.set_env_capability("compute", doc="CLUSTER.md")
            self.assertEqual(updated2["capabilities"]["compute"]["skill"], "demo-slurm")
            self.assertEqual(updated2["capabilities"]["compute"]["doc"], "CLUSTER.md")

            # Second capability
            store.set_env_capability("telemetry", status="DRAFT", notes="W&B offline mirror")
            _, reloaded = store.load_env_config()
            self.assertEqual(set(reloaded["capabilities"].keys()), {"compute", "telemetry"})


class BriefAndReviewContextTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.env_file = self.base / "env.json"
        self.env_patch = mock.patch.dict(
            os.environ,
            {"RESEARCH_ENV_FILE": str(self.env_file)},
            clear=False,
        )
        self.env_patch.start()
        os.environ.pop("RESEARCH_ROOT", None)

    def tearDown(self) -> None:
        self.env_patch.stop()
        self._tmp.cleanup()

    def test_build_brief_many_worktrees_and_superseded_decisions(self) -> None:
        repo = self.base / "repo"
        _init_git_repo(repo)

        # Create 13 linked worktrees (14 total including main)
        wts: list[Path] = []
        for idx in range(1, 14):
            wt = self.base / f"wt-{idx:02d}"
            _git(repo, "worktree", "add", "-b", f"branch-{idx:02d}", str(wt))
            wts.append(wt)

        # Simulate 3 cross-host prunable worktrees (directories removed without git worktree prune)
        for prunable_wt in (wts[0], wts[1], wts[12]):
            shutil.rmtree(prunable_wt)

        parsed_wts = store.list_git_worktrees(repo)
        prunable_flags = [w for w in parsed_wts if w.get("prunable")]
        self.assertEqual(len(prunable_flags), 3)

        root = store.init_project(cwd=repo)
        store.set_env_capability(
            "compute",
            status="LOCKED",
            skill="demo-slurm",
            cost_gate="> 2 GPU-hours",
            environment="cluster-a",
        )
        store.atomic_write_text(
            root / "charter.md",
            "# Research Charter\n\nImprove reasoning accuracy on GSM8K under 8B params.\n",
        )
        store.append_decision(root, "eval", "Use 8-shot CoT prompt v2")
        store.append_decision(root, "baseline", "[SUPERSEDED] Old greedy decode bug")
        store.append_decision(root, "data", "Deduplicate train against GSM8K test [SUPERSEDED]")
        store.append_decision(root, "data", "Pin dataset revision sha256:abc123")

        # Tie active running + planned runs to 2 linked worktrees; historical done run to a 3rd
        store.create_experiment(
            root,
            "Active GRPO run",
            thread="rl",
            status="running",
            tier="ablation",
            host="vllab16",
            output_dir="vllab16:/var/tmp/freeman/grpo-1",
            job_id="slurm-441",
            cwd=wts[2],
        )
        store.create_experiment(
            root,
            "Planned reward shaping",
            thread="rl",
            status="planned",
            cwd=wts[5],
        )
        done_exp = store.create_experiment(
            root,
            "Historical SFT baseline",
            thread="sft",
            status="done",
            metrics={"gsm8k.acc": 0.74},
            cwd=wts[8],
        )
        inv_exp = store.create_experiment(
            root,
            "Broken tokenizer run",
            thread="rl",
            status="done",
            cwd=wts[9],
        )
        store.invalidate_experiment(root, inv_exp["id"], "EOS token mismatch", superseded_by="EXP-001")

        # Run build_brief from main repo: main + 2 active linked worktrees shown; 11 quiet summarized (3 prunable)
        output = brief.build_brief(root, cwd=repo, max_recent=5)
        self.assertIn("demo-slurm", output)
        self.assertIn("> 2 GPU-hours", output)
        self.assertIn("Improve reasoning accuracy on GSM8K", output)
        self.assertIn("Use 8-shot CoT prompt v2", output)
        self.assertIn("Pin dataset revision sha256:abc123", output)
        self.assertNotIn("Old greedy decode bug", output)
        self.assertNotIn("Deduplicate train against GSM8K test", output)
        self.assertIn("2 superseded decisions omitted", output)

        # Main + active worktrees highlighted; 11 quiet worktrees collapsed with prunable count
        self.assertIn("[main", output)
        self.assertIn("branch-03", output)
        self.assertIn("branch-06", output)
        self.assertIn("11 quiet/historical worktrees (3 prunable)", output)
        self.assertIn("lab ls --by worktrees", output)
        # Quiet worktrees should not spam the brief
        self.assertNotIn("branch-01", output)
        self.assertNotIn("branch-13", output)

        # Running experiment shows @host, compact updated timestamp, and output_dir
        self.assertIn("@vllab16", output)
        self.assertRegex(output, r"\(updated \d{4}-\d{2}-\d{2} \d{2}:\d{2}Z\)")
        self.assertIn("vllab16:/var/tmp/freeman/grpo-1", output)

        # Invalidated run visibly struck through with reason
        self.assertIn(f"~~**{inv_exp['id']}**~~", output)
        self.assertIn("EOS token mismatch", output)

        # Thread filtering
        rl_brief = brief.build_brief(root, thread="rl", cwd=repo)
        self.assertIn("Active GRPO run", rl_brief)
        self.assertNotIn(done_exp["title"], rl_brief)

    def test_build_review_context_parent_thread_and_sensitive_diff(self) -> None:
        repo = self.base / "repo"
        _init_git_repo(repo)
        root = store.init_project(cwd=repo)
        store.atomic_write_text(root / "charter.md", "# Charter\nZero test-set leakage.\n")
        store.append_decision(root, "eval", "Freeze eval harness across ablations")
        store.append_decision(root, "eval", "[SUPERSEDED] Old prompt format")

        parent = store.create_experiment(
            root,
            "SFT baseline v1",
            thread="grpo",
            status="done",
            tier="ablation",
            params={"lr": 1e-4, "kl_coef": 0.05},
            metrics={"gsm8k.acc": 0.72},
            cwd=repo,
        )
        store.update_experiment(root, parent["id"], fields={"verdict": "supports", "takeaway": "Solid baseline"})

        failed_peer = store.create_experiment(
            root,
            "High LR collapse",
            thread="grpo",
            parent=parent["id"],
            status="failed",
            params={"lr": 5e-3},
            cwd=repo,
        )
        store.update_experiment(root, failed_peer["id"], fields={"takeaway": "Grad norm exploded at step 200"})

        inv_peer = store.create_experiment(
            root,
            "Leaky eval probe",
            thread="grpo",
            parent=parent["id"],
            status="done",
            cwd=repo,
        )
        store.invalidate_experiment(root, inv_peer["id"], "Evaluated on train split by mistake")

        target = store.create_experiment(
            root,
            "GRPO claim candidate",
            thread="grpo",
            parent=parent["id"],
            status="planned",
            tier="claim",
            decision_rule="Beat baseline by >= 2.0pp over 3 seeds",
            cost="12 GPU-hours",
            assumptions=["KL coeff 0.02 prevents drift", "Same prompt template as parent"],
            params={"lr": 1e-4, "kl_coef": 0.02, "group_size": 8},
            notes="Ready for full 3-seed claim run pending review.",
            cwd=repo,
        )

        # Modify a regular model file AND sensitive eval + data files in working tree
        (repo / "model.py").write_text("def forward(x):\n    return x + 1\n", encoding="utf-8")
        (repo / "eval" / "gsm8k_eval.py").write_text(
            "def score(pred, ref):\n    return str(pred).strip() == str(ref).strip()\n",
            encoding="utf-8",
        )
        (repo / "data" / "splits.json").write_text('{"test": [1, 2, 3, 4]}\n', encoding="utf-8")

        ctx = brief.build_review_context(root, target["id"], cwd=repo)

        # Charter & filtered decisions
        self.assertIn("Zero test-set leakage.", ctx)
        self.assertIn("Freeze eval harness across ablations", ctx)
        self.assertNotIn("Old prompt format", ctx)
        self.assertIn("1 superseded decision omitted", ctx)

        # Target details, assumptions, notes
        self.assertIn("GRPO claim candidate", ctx)
        self.assertIn("Beat baseline by >= 2.0pp over 3 seeds", ctx)
        self.assertIn("KL coeff 0.02 prevents drift", ctx)
        self.assertIn("Ready for full 3-seed claim run pending review.", ctx)

        # Parent summary & param diff
        self.assertIn(f"## Parent Experiment: {parent['id']}", ctx)
        self.assertIn("SFT baseline v1", ctx)
        self.assertIn("`kl_coef`: `0.05` -> `0.02`", ctx)
        self.assertIn("`group_size`: _(added)_ `8`", ctx)

        # Thread history includes failed and invalidated peers
        self.assertIn("## Thread History: grpo", ctx)
        self.assertIn(failed_peer["id"], ctx)
        self.assertIn("Grad norm exploded at step 200", ctx)
        self.assertIn(inv_peer["id"], ctx)
        self.assertIn("Evaluated on train split by mistake", ctx)

        # Live diff and sensitive file warning
        self.assertIn("live git diff HEAD", ctx)
        self.assertIn("WARNING — Eval / Metric / Data Files Touched", ctx)
        warning_section = ctx.split("WARNING — Eval / Metric / Data Files Touched")[1].split("```diff")[0]
        self.assertIn("eval/gsm8k_eval.py", warning_section)
        self.assertIn("data/splits.json", warning_section)
        self.assertNotIn("model.py", warning_section)

        # Stored git.patch takes precedence when captured
        store.update_experiment(root, target["id"], capture_git_patch=True, cwd=repo)
        _git(repo, "checkout", "--", ".")
        ctx_from_patch = brief.build_review_context(root, target["id"], cwd=repo)
        self.assertIn("Source:** git.patch", ctx_from_patch)
        self.assertIn("eval/gsm8k_eval.py", ctx_from_patch)


if __name__ == "__main__":
    unittest.main()
