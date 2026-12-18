"""Two-layer role/backend model default configuration and cross-backend-safe resolution."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

from swarm_cli import backends, board

VALID_ROLES: tuple[str, ...] = ("orchestrator", "worker")

_CONFIG_ENV_VARS: tuple[str, ...] = (
    "SWARM_CONFIG_FILE",
    "SWARM_BACKEND",
    "SWARM_MODEL",
    "SWARM_ORCHESTRATOR_BACKEND",
    "SWARM_ORCHESTRATOR_MODEL",
    "SWARM_WORKER_BACKEND",
    "SWARM_WORKER_MODEL",
)

_BUILTIN_DEFAULT: dict[str, Any] = {
    "default_backend": "cursor",
    "roles": {
        "orchestrator": {"backend": "cursor", "model": ""},
        "worker": {"backend": "cursor", "model": ""},
    },
    "backends": {b: {"model": ""} for b in backends.VALID_BACKENDS},
}


def validate_role(role: str) -> str:
    """Normalize and validate a swarm role name."""
    norm = (role or "").strip().lower()
    if norm not in VALID_ROLES:
        allowed = ", ".join(VALID_ROLES)
        raise ValueError(f"Unknown role {role!r}; expected one of: {allowed}")
    return norm


def shipped_config_path() -> Path:
    """Return path to the shipped default config (`swarm/config.json`)."""
    return Path(__file__).resolve().parents[1] / "config.json"


def user_config_path() -> Path:
    """Return user/host override config path: ${SWARM_CONFIG_FILE:-${XDG_CONFIG_HOME:-~/.config}/swarm/config.json}."""
    env_file = os.environ.get("SWARM_CONFIG_FILE", "").strip()
    if env_file:
        return Path(env_file).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".config")
    return base / "swarm" / "config.json"


def _read_json_object(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in swarm config {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid swarm config (expected JSON object): {path}")
    return raw


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = copy.deepcopy(val)
    return merged


def _merge_config_layers(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Deep-merge an override config layer onto base without leaking cross-backend role models."""
    merged = _deep_merge(base, override)
    override_roles = override.get("roles")
    base_roles = base.get("roles")
    if isinstance(override_roles, dict) and isinstance(base_roles, dict):
        base_default_b = str(base.get("default_backend") or "cursor").strip().lower()
        for role_name, role_ov in override_roles.items():
            if not isinstance(role_ov, dict):
                continue
            ov_backend = str(role_ov.get("backend") or "").strip().lower()
            if not ov_backend or "model" in role_ov:
                continue
            base_role = base_roles.get(role_name)
            if isinstance(base_role, dict):
                base_backend = str(base_role.get("backend") or base_default_b).strip().lower()
                if ov_backend != base_backend:
                    merged["roles"][role_name]["model"] = ""
    return merged


def load_user_config(path: Path | None = None) -> dict[str, Any]:
    """Load only the user/host override config dict (or {} if absent)."""
    return _read_json_object(path or user_config_path())


def load_config(
    *,
    shipped_path: Path | None = None,
    user_path: Path | None = None,
) -> dict[str, Any]:
    """Load effective config by deep-merging shipped defaults and user/host overrides."""
    shipped = _read_json_object(shipped_path or shipped_config_path())
    user = _read_json_object(user_path or user_config_path())
    cfg = _merge_config_layers(_BUILTIN_DEFAULT, shipped)
    cfg = _merge_config_layers(cfg, user)
    return cfg


def _clean_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _config_default_backend(cfg: dict[str, Any]) -> str:
    raw = _clean_str(cfg.get("default_backend"))
    return backends.validate_backend(raw) if raw else "cursor"


def resolve_default_backend(*, cfg: dict[str, Any] | None = None) -> str:
    """Resolve fallback default backend: SWARM_BACKEND > cfg.default_backend > 'cursor'."""
    env_b = os.environ.get("SWARM_BACKEND", "").strip().lower()
    if env_b:
        return backends.validate_backend(env_b)
    resolved_cfg = load_config() if cfg is None else cfg
    return _config_default_backend(resolved_cfg)


def resolve_backend_model(backend: str, *, cfg: dict[str, Any] | None = None) -> str:
    """Return configured fallback model slug for `backend` (or '')."""
    b = backends.validate_backend(backend)
    resolved_cfg = load_config() if cfg is None else cfg
    backends_map = resolved_cfg.get("backends")
    if isinstance(backends_map, dict):
        entry = backends_map.get(b)
        if isinstance(entry, dict):
            return _clean_str(entry.get("model"))
    return ""


def resolve_role(
    role: str,
    *,
    backend_override: str | None = None,
    model_override: str | None = None,
    cfg: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Resolve effective `(backend, model)` for `role` ('orchestrator' or 'worker').

    Backend precedence:
      backend_override > SWARM_<ROLE>_BACKEND > SWARM_BACKEND > cfg.roles.<role>.backend > cfg.default_backend > "cursor"

    Model precedence (cross-backend safe):
      model_override (if not None) > SWARM_<ROLE>_MODEL > SWARM_MODEL >
      (cfg.roles.<role>.model ONLY if resolved_backend == role_backend) >
      cfg.backends[resolved_backend].model > ""
    """
    norm_role = validate_role(role)
    resolved_cfg = load_config() if cfg is None else cfg
    cfg_default_b = _config_default_backend(resolved_cfg)

    roles_map = resolved_cfg.get("roles")
    role_cfg = roles_map.get(norm_role) if isinstance(roles_map, dict) else None
    if not isinstance(role_cfg, dict):
        role_cfg = {}

    cfg_role_b_raw = _clean_str(role_cfg.get("backend"))
    cfg_role_b = backends.validate_backend(cfg_role_b_raw) if cfg_role_b_raw else cfg_default_b
    cfg_role_m = _clean_str(role_cfg.get("model"))

    role_env_prefix = "SWARM_ORCHESTRATOR" if norm_role == "orchestrator" else "SWARM_WORKER"
    env_role_b = os.environ.get(f"{role_env_prefix}_BACKEND", "").strip().lower()
    env_global_b = os.environ.get("SWARM_BACKEND", "").strip().lower()

    if backend_override is not None and backend_override.strip():
        resolved_backend = backends.validate_backend(backend_override)
    elif env_role_b:
        resolved_backend = backends.validate_backend(env_role_b)
    elif env_global_b:
        resolved_backend = backends.validate_backend(env_global_b)
    else:
        resolved_backend = cfg_role_b

    if model_override is not None:
        return resolved_backend, model_override.strip()

    env_role_m = os.environ.get(f"{role_env_prefix}_MODEL", "").strip()
    if env_role_m:
        return resolved_backend, env_role_m

    env_global_m = os.environ.get("SWARM_MODEL", "").strip()
    if env_global_m:
        return resolved_backend, env_global_m

    if resolved_backend == cfg_role_b and cfg_role_m:
        return resolved_backend, cfg_role_m

    return resolved_backend, resolve_backend_model(resolved_backend, cfg=resolved_cfg)


def resolve_start_defaults(
    *,
    backend: str | None = None,
    model: str | None = None,
    worker_backend: str | None = None,
    worker_model: str | None = None,
    cfg: dict[str, Any] | None = None,
) -> tuple[str, str, str, str]:
    """Resolve `(orch_backend, orch_model, worker_backend, worker_model)` for `swarm start`.

    - `--backend` / `--model` override the orchestrator.
    - If `--worker-backend` is passed: workers use it (and `--worker-model` if passed, else
      worker/backend defaults for that backend — never inheriting orchestrator `--model`).
    - Else if `--backend` is explicitly passed: workers inherit `--backend` (and if `--model`
      was ALSO explicitly passed without `--worker-model`, inherit `--model` for that same
      backend; otherwise resolve worker/backend default for that backend).
    - Else (neither `--backend` nor `--worker-backend` passed): orchestrator uses
      `resolve_role("orchestrator")` and workers use `resolve_role("worker")`.
    """
    resolved_cfg = load_config() if cfg is None else cfg
    orch_backend, orch_model = resolve_role(
        "orchestrator",
        backend_override=backend,
        model_override=model,
        cfg=resolved_cfg,
    )

    if worker_backend is not None:
        eff_w_backend: str | None = worker_backend
        eff_w_model: str | None = worker_model
    elif backend is not None:
        eff_w_backend = backend
        eff_w_model = worker_model if worker_model is not None else model
    else:
        eff_w_backend = None
        eff_w_model = worker_model

    w_backend, w_model = resolve_role(
        "worker",
        backend_override=eff_w_backend,
        model_override=eff_w_model,
        cfg=resolved_cfg,
    )
    return orch_backend, orch_model, w_backend, w_model


def resolve_add_worker(
    meta: dict[str, Any],
    *,
    backend_override: str | None = None,
    model_override: str | None = None,
    cfg: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Resolve `(backend, model)` for `swarm add` without cross-backend model leakage.

    - Backend: `backend_override` > `meta.worker_backend` > `meta.default_backend` > `"cursor"`
    - Model: `model_override` (if not None) > (`meta.worker_model` ONLY if resolved backend ==
      `meta.worker_backend`) > `cfg.backends[resolved_backend].model` > `""`
    """
    meta_wb_raw = _clean_str(meta.get("worker_backend")) or _clean_str(meta.get("default_backend")) or "cursor"
    meta_wb = backends.validate_backend(meta_wb_raw)
    if "worker_model" in meta:
        meta_wm = _clean_str(meta.get("worker_model"))
    else:
        meta_wm = _clean_str(meta.get("default_model"))

    resolved_backend = (
        backends.validate_backend(backend_override)
        if backend_override is not None and backend_override.strip()
        else meta_wb
    )

    if model_override is not None:
        return resolved_backend, model_override.strip()

    if resolved_backend == meta_wb:
        return resolved_backend, meta_wm

    resolved_cfg = load_config() if cfg is None else cfg
    return resolved_backend, resolve_backend_model(resolved_backend, cfg=resolved_cfg)


def update_user_config(
    *,
    default_backend: str | None = None,
    role: str | None = None,
    role_backend: str | None = None,
    role_model: str | None = None,
    backend_default: str | None = None,
    backend_model: str | None = None,
    user_path: Path | None = None,
    shipped_path: Path | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Atomically apply partial updates to the user/host override config file."""
    if default_backend is None and role is None and backend_default is None:
        raise ValueError("Nothing to update; pass --default-backend, --role, or --backend-default.")

    target = user_path or user_config_path()
    current_user = load_user_config(target)
    effective_before = load_config(shipped_path=shipped_path, user_path=target)
    updated = copy.deepcopy(current_user)

    if default_backend is not None:
        updated["default_backend"] = backends.validate_backend(default_backend)

    if role is not None:
        norm_role = validate_role(role)
        if role_backend is None and role_model is None:
            raise ValueError("--role requires at least one of --backend or --model.")
        roles_dict = updated.setdefault("roles", {})
        if not isinstance(roles_dict, dict):
            roles_dict = {}
            updated["roles"] = roles_dict
        role_entry = roles_dict.setdefault(norm_role, {})
        if not isinstance(role_entry, dict):
            role_entry = {}
            roles_dict[norm_role] = role_entry

        prev_role_cfg = effective_before.get("roles", {}).get(norm_role, {})
        prev_backend = _clean_str(prev_role_cfg.get("backend")) or _config_default_backend(effective_before)

        if role_backend is not None:
            new_backend = backends.validate_backend(role_backend)
            role_entry["backend"] = new_backend
            if role_model is None and new_backend != prev_backend:
                role_entry["model"] = ""
        if role_model is not None:
            role_entry["model"] = role_model.strip()

    if backend_default is not None:
        if backend_model is None:
            raise ValueError("--backend-default requires --model (pass --model \"\" to clear).")
        norm_backend = backends.validate_backend(backend_default)
        backends_dict = updated.setdefault("backends", {})
        if not isinstance(backends_dict, dict):
            backends_dict = {}
            updated["backends"] = backends_dict
        b_entry = backends_dict.setdefault(norm_backend, {})
        if not isinstance(b_entry, dict):
            b_entry = {}
            backends_dict[norm_backend] = b_entry
        b_entry["model"] = backend_model.strip()

    board.atomic_write_json(target, updated)
    return target, updated


def effective_summary(
    *,
    shipped_path: Path | None = None,
    user_path: Path | None = None,
) -> dict[str, Any]:
    """Return structured active paths, env overrides, and resolved role/backend defaults."""
    s_path = shipped_path or shipped_config_path()
    u_path = user_path or user_config_path()
    cfg = load_config(shipped_path=s_path, user_path=u_path)
    orch_b, orch_m = resolve_role("orchestrator", cfg=cfg)
    work_b, work_m = resolve_role("worker", cfg=cfg)
    env_overrides = {
        var: os.environ[var].strip()
        for var in _CONFIG_ENV_VARS
        if os.environ.get(var, "").strip()
    }
    return {
        "shipped_config": str(s_path),
        "shipped_exists": s_path.is_file(),
        "user_config": str(u_path),
        "user_exists": u_path.is_file(),
        "default_backend": resolve_default_backend(cfg=cfg),
        "roles": {
            "orchestrator": {"backend": orch_b, "model": orch_m},
            "worker": {"backend": work_b, "model": work_m},
        },
        "backends": {
            b: {"model": resolve_backend_model(b, cfg=cfg)}
            for b in backends.VALID_BACKENDS
        },
        "env_overrides": env_overrides,
    }
