"""Comprehensive tests for swarm_cli.config, `swarm config`, `--worker-*`, and cross-backend safety."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

_SWARM_ROOT = Path(__file__).resolve().parents[1]
_SWARM_BIN = _SWARM_ROOT / "bin" / "swarm"
if str(_SWARM_ROOT) not in sys.path:
    sys.path.insert(0, str(_SWARM_ROOT))

from swarm_cli import board, cli, config


_ENV_KEYS = (
    "SWARM_CONFIG_FILE",
    "XDG_CONFIG_HOME",
    "SWARM_BACKEND",
    "SWARM_MODEL",
    "SWARM_ORCHESTRATOR_BACKEND",
    "SWARM_ORCHESTRATOR_MODEL",
    "SWARM_WORKER_BACKEND",
    "SWARM_WORKER_MODEL",
    "SWARM_DIR",
    "SWARM_AGENT",
    "SWARM_RUN_ID",
    "SWARM_WORKTREE",
    "SWARM_BRANCH",
    "SWARM_WORKTREE_DIR",
    "SWARM_MOCK_CMD",
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        text=True,
        capture_output=True,
        check=True,
    ).stdout


def _run_swarm(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    stdin_text: str | None = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(_SWARM_BIN), *args],
        cwd=str(cwd),
        env=env,
        input=stdin_text,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


class ConfigUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="swarm-test-config-")
        self.base = Path(self.tmp.name)
        self.user_cfg_path = self.base / "user" / "config.json"
        self._saved_env = {k: os.environ.get(k) for k in _ENV_KEYS}
        for k in _ENV_KEYS:
            os.environ.pop(k, None)
        os.environ["SWARM_CONFIG_FILE"] = str(self.user_cfg_path)

    def tearDown(self) -> None:
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_shipped_defaults(self) -> None:
        self.assertTrue(config.shipped_config_path().is_file())
        cfg = config.load_config()
        self.assertEqual(cfg["default_backend"], "cursor")
        self.assertEqual(config.resolve_role("orchestrator", cfg=cfg), ("cursor", "gemini-4-neon-xhigh"))
        self.assertEqual(config.resolve_role("worker", cfg=cfg), ("cursor", "gpt-6.3-astra-xhigh"))
        self.assertEqual(config.resolve_backend_model("cursor", cfg=cfg), "gpt-6.3-astra-xhigh")
        for other in ("claude", "codex", "agy", "mock"):
            self.assertEqual(config.resolve_backend_model(other, cfg=cfg), "")

    def test_user_config_path_resolution_env_and_xdg(self) -> None:
        self.assertEqual(config.user_config_path(), self.user_cfg_path)
        os.environ.pop("SWARM_CONFIG_FILE", None)
        xdg_dir = self.base / "xdg-cfg"
        os.environ["XDG_CONFIG_HOME"] = str(xdg_dir)
        self.assertEqual(config.user_config_path(), xdg_dir / "swarm" / "config.json")

    def test_user_override_deep_merge_and_cross_backend_role_switch_safety(self) -> None:
        # Override only worker model -> orchestrator stays shipped default.
        board.atomic_write_json(
            self.user_cfg_path,
            {
                "roles": {"worker": {"model": "custom-cursor-worker"}},
                "backends": {"claude": {"model": "sonnet-4.5"}},
            },
        )
        cfg = config.load_config()
        self.assertEqual(config.resolve_role("orchestrator", cfg=cfg), ("cursor", "gemini-4-neon-xhigh"))
        self.assertEqual(config.resolve_role("worker", cfg=cfg), ("cursor", "custom-cursor-worker"))
        self.assertEqual(config.resolve_backend_model("claude", cfg=cfg), "sonnet-4.5")
        self.assertEqual(config.resolve_backend_model("cursor", cfg=cfg), "gpt-6.3-astra-xhigh")

        # Hand-edited override switches orchestrator backend to claude without specifying model:
        # must NOT inherit cursor's gemini-4-neon-xhigh; should fall through to backends.claude.model.
        board.atomic_write_json(
            self.user_cfg_path,
            {
                "roles": {"orchestrator": {"backend": "claude"}},
                "backends": {"claude": {"model": "opus-4"}},
            },
        )
        cfg2 = config.load_config()
        self.assertEqual(config.resolve_role("orchestrator", cfg=cfg2), ("claude", "opus-4"))
        self.assertEqual(config.resolve_role("worker", cfg=cfg2), ("cursor", "gpt-6.3-astra-xhigh"))

        # Switching orchestrator backend to codex (no codex backend model) resolves to "".
        board.atomic_write_json(self.user_cfg_path, {"roles": {"orchestrator": {"backend": "codex"}}})
        cfg3 = config.load_config()
        self.assertEqual(config.resolve_role("orchestrator", cfg=cfg3), ("codex", ""))

    def test_invalid_user_config_raises_value_error(self) -> None:
        self.user_cfg_path.parent.mkdir(parents=True, exist_ok=True)
        self.user_cfg_path.write_text("{bad json", encoding="utf-8")
        with self.assertRaises(ValueError):
            config.load_config()

        self.user_cfg_path.write_text('["not", "an", "object"]', encoding="utf-8")
        with self.assertRaises(ValueError):
            config.load_config()

    def test_env_var_and_override_precedence_with_cross_backend_safety(self) -> None:
        # SWARM_BACKEND=claude overrides backend without leaking cursor model slugs.
        os.environ["SWARM_BACKEND"] = "claude"
        self.assertEqual(config.resolve_role("orchestrator"), ("claude", ""))
        self.assertEqual(config.resolve_role("worker"), ("claude", ""))

        # SWARM_MODEL applies over backend default, and role-specific env overrides global env.
        os.environ["SWARM_MODEL"] = "global-m"
        self.assertEqual(config.resolve_role("orchestrator"), ("claude", "global-m"))
        self.assertEqual(config.resolve_role("worker"), ("claude", "global-m"))

        os.environ["SWARM_ORCHESTRATOR_BACKEND"] = "agy"
        os.environ["SWARM_ORCHESTRATOR_MODEL"] = "orch-env-m"
        os.environ["SWARM_WORKER_BACKEND"] = "codex"
        os.environ["SWARM_WORKER_MODEL"] = "worker-env-m"
        self.assertEqual(config.resolve_role("orchestrator"), ("agy", "orch-env-m"))
        self.assertEqual(config.resolve_role("worker"), ("codex", "worker-env-m"))

        # Explicit CLI override beats all env vars, including explicit empty model "".
        self.assertEqual(
            config.resolve_role("orchestrator", backend_override="mock", model_override=""),
            ("mock", ""),
        )
        self.assertEqual(
            config.resolve_role("worker", backend_override="claude", model_override="opus"),
            ("claude", "opus"),
        )

    def test_resolve_start_defaults_matrix(self) -> None:
        # 1. Pure shipped defaults (no flags).
        self.assertEqual(
            config.resolve_start_defaults(),
            ("cursor", "gemini-4-neon-xhigh", "cursor", "gpt-6.3-astra-xhigh"),
        )

        # 2. `--backend mock` -> BOTH orchestrator & workers get mock with model "".
        self.assertEqual(
            config.resolve_start_defaults(backend="mock"),
            ("mock", "", "mock", ""),
        )

        # 3. `--backend claude --model opus` -> workers inherit claude + opus.
        self.assertEqual(
            config.resolve_start_defaults(backend="claude", model="opus"),
            ("claude", "opus", "claude", "opus"),
        )

        # 4. `--backend claude --model opus --worker-backend codex` -> NO opus leak into codex!
        self.assertEqual(
            config.resolve_start_defaults(backend="claude", model="opus", worker_backend="codex"),
            ("claude", "opus", "codex", ""),
        )

        # 5. `--backend claude --model opus --worker-backend codex --worker-model gpt-5.3-codex`
        self.assertEqual(
            config.resolve_start_defaults(
                backend="claude",
                model="opus",
                worker_backend="codex",
                worker_model="gpt-5.3-codex",
            ),
            ("claude", "opus", "codex", "gpt-5.3-codex"),
        )

        # 6. `--model gemini-4-pro` (without --backend) -> overrides orchestrator only; worker stays default.
        self.assertEqual(
            config.resolve_start_defaults(model="gemini-4-pro"),
            ("cursor", "gemini-4-pro", "cursor", "gpt-6.3-astra-xhigh"),
        )

        # 7. `--worker-backend codex --worker-model o3` (without --backend) -> orchestrator stays default.
        self.assertEqual(
            config.resolve_start_defaults(worker_backend="codex", worker_model="o3"),
            ("cursor", "gemini-4-neon-xhigh", "codex", "o3"),
        )

        # 8. `--backend claude --model opus --worker-model ""` -> explicit empty clears worker model.
        self.assertEqual(
            config.resolve_start_defaults(backend="claude", model="opus", worker_model=""),
            ("claude", "opus", "claude", ""),
        )

        # 9. `--backend claude --worker-backend cursor` -> worker gets cursor role default.
        self.assertEqual(
            config.resolve_start_defaults(backend="claude", worker_backend="cursor"),
            ("claude", "", "cursor", "gpt-6.3-astra-xhigh"),
        )

    def test_resolve_add_worker_cross_backend_non_leak(self) -> None:
        board.atomic_write_json(
            self.user_cfg_path,
            {"backends": {"codex": {"model": "gpt-5.3-codex-xhigh"}}},
        )
        meta = {
            "default_backend": "claude",
            "default_model": "opus",
            "worker_backend": "claude",
            "worker_model": "sonnet-4",
        }
        # Default add inherits worker_backend + worker_model.
        self.assertEqual(config.resolve_add_worker(meta), ("claude", "sonnet-4"))
        # Same backend explicit flag inherits worker_model.
        self.assertEqual(config.resolve_add_worker(meta, backend_override="claude"), ("claude", "sonnet-4"))
        # Different backend NEVER leaks claude's sonnet-4; uses target backend default instead!
        self.assertEqual(config.resolve_add_worker(meta, backend_override="codex"), ("codex", "gpt-5.3-codex-xhigh"))
        self.assertEqual(config.resolve_add_worker(meta, backend_override="mock"), ("mock", ""))
        self.assertEqual(config.resolve_add_worker(meta, backend_override="agy"), ("agy", ""))
        self.assertEqual(config.resolve_add_worker(meta, backend_override="cursor"), ("cursor", "gpt-6.3-astra-xhigh"))
        # Explicit --model override always wins (including explicit "").
        self.assertEqual(
            config.resolve_add_worker(meta, backend_override="codex", model_override="custom-codex"),
            ("codex", "custom-codex"),
        )
        self.assertEqual(config.resolve_add_worker(meta, model_override=""), ("claude", ""))

        # Legacy meta without worker_backend/worker_model keys falls back to default_backend/default_model safely.
        legacy_meta = {"default_backend": "claude", "default_model": "opus"}
        self.assertEqual(config.resolve_add_worker(legacy_meta), ("claude", "opus"))
        self.assertEqual(config.resolve_add_worker(legacy_meta, backend_override="mock"), ("mock", ""))


class ConfigCLITests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="swarm-test-config-cli-")
        self.base = Path(self.tmp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.wt_dir = self.base / "worktrees"
        self.user_cfg = self.base / "cfg" / "swarm-config.json"

        _git(self.repo, "init")
        _git(self.repo, "config", "user.name", "Test")
        _git(self.repo, "config", "user.email", "test@local")
        (self.repo / "a.txt").write_text("hello\n", encoding="utf-8")
        _git(self.repo, "add", "a.txt")
        _git(self.repo, "commit", "-m", "init")

    def tearDown(self) -> None:
        swarm_state = self.repo / ".git" / "swarm"
        if swarm_state.is_dir():
            for child in swarm_state.iterdir():
                if (child / "meta.json").is_file():
                    _run_swarm(["stop", child.name], cwd=self.repo, env=self._env())
        self.tmp.cleanup()

    def _env(self, mock_script: Path | None = None, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = os.environ.copy()
        for k in _ENV_KEYS:
            env.pop(k, None)
        env["SWARM_CONFIG_FILE"] = str(self.user_cfg)
        env["SWARM_WORKTREE_DIR"] = str(self.wt_dir)
        if mock_script is not None:
            env["SWARM_MOCK_CMD"] = str(mock_script)
        if extra:
            env.update(extra)
        return env

    def test_swarm_config_show_path_set_and_validation(self) -> None:
        env = self._env()

        # `swarm config path` prints exact user config path.
        p_path = _run_swarm(["config", "path"], cwd=self.repo, env=env)
        self.assertEqual(p_path.returncode, 0, msg=p_path.stderr)
        self.assertEqual(p_path.stdout.strip(), str(self.user_cfg))

        # `swarm config` (bare) and `swarm config show --json` reflect shipped defaults.
        p_bare = _run_swarm(["config"], cwd=self.repo, env=env)
        self.assertEqual(p_bare.returncode, 0, msg=p_bare.stderr)
        self.assertIn("gemini-4-neon-xhigh", p_bare.stdout)
        self.assertIn("gpt-6.3-astra-xhigh", p_bare.stdout)
        self.assertIn(str(self.user_cfg), p_bare.stdout)

        p_json = _run_swarm(["config", "show", "--json"], cwd=self.repo, env=env)
        self.assertEqual(p_json.returncode, 0, msg=p_json.stderr)
        data = json.loads(p_json.stdout)
        self.assertFalse(data["user_exists"])
        self.assertEqual(data["roles"]["orchestrator"], {"backend": "cursor", "model": "gemini-4-neon-xhigh"})
        self.assertEqual(data["roles"]["worker"], {"backend": "cursor", "model": "gpt-6.3-astra-xhigh"})

        # `swarm config --json` shorthand also works.
        p_json2 = _run_swarm(["config", "--json"], cwd=self.repo, env=env)
        self.assertEqual(p_json2.returncode, 0, msg=p_json2.stderr)
        self.assertEqual(json.loads(p_json2.stdout)["roles"], data["roles"])

        # `swarm config set` atomically writes user config and preserves prior keys.
        p_set1 = _run_swarm(
            ["config", "set", "--role", "orchestrator", "--backend", "claude", "--model", "opus-4"],
            cwd=self.repo,
            env=env,
        )
        self.assertEqual(p_set1.returncode, 0, msg=p_set1.stderr)
        self.assertTrue(self.user_cfg.is_file())

        p_set2 = _run_swarm(
            ["config", "set", "--backend-default", "codex", "--model", "gpt-5.3-codex"],
            cwd=self.repo,
            env=env,
        )
        self.assertEqual(p_set2.returncode, 0, msg=p_set2.stderr)

        # Switching role backend without --model clears inherited cursor model (no cross-backend leak).
        p_set3 = _run_swarm(
            ["config", "set", "--role", "worker", "--backend", "codex"],
            cwd=self.repo,
            env=env,
        )
        self.assertEqual(p_set3.returncode, 0, msg=p_set3.stderr)

        p_set4 = _run_swarm(
            ["config", "set", "--default-backend", "claude"],
            cwd=self.repo,
            env=env,
        )
        self.assertEqual(p_set4.returncode, 0, msg=p_set4.stderr)

        p_after = _run_swarm(["config", "show", "--json"], cwd=self.repo, env=env)
        self.assertEqual(p_after.returncode, 0, msg=p_after.stderr)
        after = json.loads(p_after.stdout)
        self.assertTrue(after["user_exists"])
        self.assertEqual(after["default_backend"], "claude")
        self.assertEqual(after["roles"]["orchestrator"], {"backend": "claude", "model": "opus-4"})
        self.assertEqual(after["roles"]["worker"], {"backend": "codex", "model": "gpt-5.3-codex"})
        self.assertEqual(after["backends"]["codex"]["model"], "gpt-5.3-codex")

        # Clearing a backend default model via `--model ""`.
        p_clear = _run_swarm(
            ["config", "set", "--backend-default", "codex", "--model", ""],
            cwd=self.repo,
            env=env,
        )
        self.assertEqual(p_clear.returncode, 0, msg=p_clear.stderr)
        after_clear = json.loads(_run_swarm(["config", "show", "--json"], cwd=self.repo, env=env).stdout)
        self.assertEqual(after_clear["backends"]["codex"]["model"], "")
        self.assertEqual(after_clear["roles"]["worker"], {"backend": "codex", "model": ""})

        # Invalid `swarm config set` flag combinations exit 2 with clear errors.
        for bad_args in (
            ["config", "set"],
            ["config", "set", "--backend", "claude"],
            ["config", "set", "--model", "opus"],
            ["config", "set", "--role", "worker"],
            ["config", "set", "--backend-default", "codex"],
            ["config", "set", "--role", "worker", "--backend-default", "codex", "--model", "x"],
        ):
            bad = _run_swarm(bad_args, cwd=self.repo, env=env)
            self.assertEqual(bad.returncode, 2, msg=f"Expected exit 2 for {bad_args}, got {bad.returncode}")

    def test_start_worker_flags_add_non_leak_and_status_wide_models_e2e(self) -> None:
        mock_script = self.base / "mock_models.py"
        mock_script.write_text(
            """
import json, os, subprocess, sys
from pathlib import Path

prompt = sys.stdin.read()
agent = os.environ["SWARM_AGENT"]
sdir = Path(os.environ["SWARM_DIR"])
chat_id = sys.argv[sys.argv.index("--chat-id") + 1]
model = sys.argv[sys.argv.index("--model") + 1]

if agent == "orchestrator":
    if "WORKERS_DONE" in prompt:
        (sdir / "report.md").write_text(f"orch_model={model}\\n{prompt}\\n", encoding="utf-8")
    else:
        assert "default worker: `mock/worker-astra-xhigh`" in prompt, prompt
        # Inherit run worker defaults (mock + worker-astra-xhigh).
        subprocess.run(["swarm", "add", "w-default", "report your model"], check=True)
        # Explicit worker model override (also long slug to test `swarm status` alignment).
        subprocess.run(
            ["swarm", "add", "w-custom", "--model", "claude-opus-4-8[context=1m,effort=high]", "report your model"],
            check=True,
        )
elif agent == "w-default":
    subprocess.run(["swarm", "post", f"@w-custom default_worker_model={model}"], check=True)
elif agent == "w-custom":
    if "default_worker_model=" in prompt:
        subprocess.run(
            ["swarm", "post", f"@orchestrator [done] WORKERS_DONE custom_worker_model={model}"],
            check=True,
        )

print(json.dumps({"session_id": chat_id, "model": model}))
""",
            encoding="utf-8",
        )
        env = self._env(mock_script)
        proc = _run_swarm(
            [
                "start",
                "--brief",
                "-",
                "--backend",
                "mock",
                "--model",
                "gemini-4-neon-xhigh",
                "--worker-backend",
                "mock",
                "--worker-model",
                "worker-astra-xhigh",
                "--wait",
            ],
            cwd=self.repo,
            env=env,
            stdin_text="Verify orchestrator vs worker model defaults.",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        self.assertIn("orch_model=gemini-4-neon-xhigh", proc.stdout)
        self.assertIn("custom_worker_model=claude-opus-4-8[context=1m,effort=high]", proc.stdout)

        runs = list((self.repo / ".git" / "swarm").iterdir())
        self.assertEqual(len(runs), 1)
        run_dir = runs[0]
        meta = board.load_meta(run_dir)
        self.assertEqual(meta["default_backend"], "mock")
        self.assertEqual(meta["default_model"], "gemini-4-neon-xhigh")
        self.assertEqual(meta["worker_backend"], "mock")
        self.assertEqual(meta["worker_model"], "worker-astra-xhigh")
        self.assertEqual(meta["agents"]["orchestrator"]["model"], "gemini-4-neon-xhigh")
        self.assertEqual(meta["agents"]["w-default"]["model"], "worker-astra-xhigh")
        self.assertEqual(meta["agents"]["w-custom"]["model"], "claude-opus-4-8[context=1m,effort=high]")

        # Verify `swarm status` prints full untruncated wide slugs cleanly aligned.
        st = _run_swarm(["status", run_dir.name], cwd=self.repo, env=env)
        self.assertEqual(st.returncode, 0, msg=st.stderr)
        self.assertIn("workers: mock (worker-astra-xhigh)", st.stdout)
        self.assertIn("gemini-4-neon-xhigh", st.stdout)
        self.assertIn("worker-astra-xhigh", st.stdout)
        self.assertIn("claude-opus-4-8[context=1m,effort=high]", st.stdout)
        # All agent rows should have the `turns=` column aligned at the exact same offset.
        agent_lines = [ln for ln in st.stdout.splitlines() if "turns=" in ln]
        self.assertEqual(len(agent_lines), 3)
        turns_cols = {ln.index("turns=") for ln in agent_lines}
        self.assertEqual(len(turns_cols), 1, msg=f"Misaligned status lines:\n{st.stdout}")

    def test_2tier_init_and_add_cross_backend_non_leak_cli(self) -> None:
        mock_noop = self.base / "mock_noop.py"
        mock_noop.write_text(
            'import json, sys; print(json.dumps({"session_id": sys.argv[sys.argv.index("--chat-id")+1]}))\n',
            encoding="utf-8",
        )
        env = self._env(mock_noop)

        init_proc = _run_swarm(["init", "--backend", "mock", "--model", "mock-worker-m"], cwd=self.repo, env=env)
        self.assertEqual(init_proc.returncode, 0, msg=init_proc.stderr)
        kv = {}
        for line in init_proc.stdout.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                kv[k.strip()] = v.strip()
        run_id = kv["id"]
        run_dir = Path(kv["dir"])

        # Same backend worker inherits `mock-worker-m`.
        add1 = _run_swarm(["add", "w-same", "same backend"], cwd=self.repo, env=env)
        self.assertEqual(add1.returncode, 0, msg=add1.stderr)

        # Different backend (`codex`) MUST NOT leak `mock-worker-m` (resolves codex backend default "").
        add2 = _run_swarm(["add", "w-codex", "--backend", "codex", "cross backend"], cwd=self.repo, env=env)
        self.assertEqual(add2.returncode, 0, msg=add2.stderr)

        # Different backend (`cursor`) resolves shipped `backends.cursor.model` ("gpt-6.3-astra-xhigh").
        add3 = _run_swarm(["add", "w-cursor", "--backend", "cursor", "cursor worker"], cwd=self.repo, env=env)
        self.assertEqual(add3.returncode, 0, msg=add3.stderr)

        meta = board.load_meta(run_dir)
        self.assertEqual(meta["agents"]["w-same"]["backend"], "mock")
        self.assertEqual(meta["agents"]["w-same"]["model"], "mock-worker-m")
        self.assertEqual(meta["agents"]["w-codex"]["backend"], "codex")
        self.assertEqual(meta["agents"]["w-codex"]["model"], "")
        self.assertEqual(meta["agents"]["w-cursor"]["backend"], "cursor")
        self.assertEqual(meta["agents"]["w-cursor"]["model"], "gpt-6.3-astra-xhigh")

        _run_swarm(["stop", run_id], cwd=self.repo, env=env)

    def test_parser_subcommand_count_is_15(self) -> None:
        parser = cli.build_parser()
        subparsers_action = next(
            act for act in parser._actions if isinstance(act, cli.argparse._SubParsersAction)
        )
        self.assertEqual(len(subparsers_action.choices), 15)
        self.assertIn("config", subparsers_action.choices)


if __name__ == "__main__":
    unittest.main()
