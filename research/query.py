"""Excel-style query, pivot, and formatting engine for `lab`.

Python 3.9-3.15 stdlib only. Used by both the CLI (`lab table`, `lab ls`,
`lab sql`) and the offline web viewer (`research.server`).
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
import statistics
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from research.store import (
    flatten_dict,
    list_experiments,
    normalize_exp_id,
    parse_kv_value,
)

CORE_FIELDS: tuple[str, ...] = (
    "id",
    "title",
    "thread",
    "parent",
    "status",
    "tier",
    "created_at",
    "updated_at",
    "decision_rule",
    "cost",
    "worktree",
    "branch",
    "git_sha",
    "git_dirty",
    "command",
    "host",
    "job_id",
    "telemetry_url",
    "output_dir",
    "verdict",
    "takeaway",
    "invalidated_reason",
    "superseded_by",
    "legacy_source",
    "tags",
    "assumptions",
)

CORE_FIELD_SET: frozenset[str] = frozenset(CORE_FIELDS)

SUPPORTED_AGGS: frozenset[str] = frozenset(
    {"mean_std", "mean", "std", "min", "max", "median", "last", "count"}
)

_WHERE_RE = re.compile(r"^\s*([^!<>=]+?)\s*(>=|<=|!=|==|>|<|=)\s*(.*)\s*$")
_IDENT_RE = re.compile(r"[^A-Za-z0-9_]")
_EXP_NUM_RE = re.compile(r"^EXP-(\d+)$", re.IGNORECASE)


def _is_numeric(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return math.isfinite(float(value))
    return False


def _to_float(value: Any) -> float | None:
    if _is_numeric(value):
        return float(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            f = float(stripped)
            return f if math.isfinite(f) else None
        except ValueError:
            return None
    return None


def _sanitize_key(key: str) -> str:
    return _IDENT_RE.sub("_", key.strip())


def _exp_sort_key(exp: dict[str, Any]) -> tuple[int, int, str]:
    exp_id = str(exp.get("id") or "")
    m = _EXP_NUM_RE.match(exp_id)
    if m:
        return (0, int(m.group(1)), exp_id)
    return (1, 0, exp_id)


def _fmt_fixed(x: float, *, scale: float | None = None) -> str:
    """Format a float consistently for mean±std and delta columns."""
    ref = abs(x) if scale is None else abs(scale)
    if scale is None and abs(x) < 1e-12:
        return "0.000"
    if ref >= 100.0:
        return f"{x:.1f}"
    if ref >= 10.0:
        return f"{x:.2f}"
    if ref >= 0.01 or ref < 1e-12:
        return f"{x:.3f}"
    return f"{x:.3g}"


def _fmt_delta(delta: float) -> str:
    if abs(delta) < 1e-12:
        return "+0.000"
    sign = "+" if delta > 0 else "-"
    return f"{sign}{_fmt_fixed(abs(delta))}"


def _fmt_scalar(value: Any, *, missing: str = "") -> str:
    if value is None:
        return missing
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return str(value)
        if value == 0.0:
            return "0"
        ax = abs(value)
        if ax < 1e-4 or ax >= 1e6:
            return f"{value:.4g}"
        text = f"{value:.4f}".rstrip("0").rstrip(".")
        return text if text != "-0" else "0"
    if isinstance(value, list):
        return ", ".join(_fmt_scalar(v) for v in value)
    if isinstance(value, dict):
        return json.dumps(value, sort_keys=True, ensure_ascii=False)
    return str(value)


class _ExpView:
    """Normalized field lookup wrapper around a hydrated experiment dict."""

    __slots__ = (
        "raw",
        "core",
        "params",
        "metrics",
        "live",
        "params_san",
        "metrics_san",
        "live_san",
    )

    def __init__(self, exp: dict[str, Any]) -> None:
        self.raw = exp
        git_info = exp.get("git") if isinstance(exp.get("git"), dict) else {}
        core = dict(exp)
        if not core.get("worktree") and isinstance(git_info, dict):
            core["worktree"] = git_info.get("worktree") or git_info.get("toplevel") or ""
        if not core.get("branch") and isinstance(git_info, dict):
            core["branch"] = git_info.get("branch") or ""
        if not core.get("git_sha") and isinstance(git_info, dict):
            core["git_sha"] = git_info.get("sha") or git_info.get("git_sha") or ""
        if core.get("git_dirty") is None and isinstance(git_info, dict):
            core["git_dirty"] = git_info.get("dirty")
        self.core = core

        raw_params = exp.get("params") if isinstance(exp.get("params"), dict) else {}
        raw_metrics = exp.get("metrics") if isinstance(exp.get("metrics"), dict) else {}
        raw_live = exp.get("live") if isinstance(exp.get("live"), dict) else {}

        self.params = flatten_dict(raw_params)
        self.metrics = flatten_dict(raw_metrics)
        self.live = flatten_dict(raw_live)

        self.params_san = {_sanitize_key(k): v for k, v in self.params.items()}
        self.metrics_san = {_sanitize_key(k): v for k, v in self.metrics.items()}
        self.live_san = {_sanitize_key(k): v for k, v in self.live.items()}

    def get(self, field: str, *, prefer: str = "default") -> Any:
        key = field.strip()
        if not key:
            return None

        # Explicit namespace prefixes: param./params., metric./metrics., live.
        if key.startswith(("param.", "params.")):
            sub = key.split(".", 1)[1]
            if sub in self.params:
                return self.params[sub]
            return self.params_san.get(_sanitize_key(sub))
        if key.startswith(("metric.", "metrics.")):
            sub = key.split(".", 1)[1]
            if sub in self.metrics:
                return self.metrics[sub]
            return self.metrics_san.get(_sanitize_key(sub))
        if key.startswith("live."):
            sub = key.split(".", 1)[1]
            if sub in self.live:
                return self.live[sub]
            return self.live_san.get(_sanitize_key(sub))

        san = _sanitize_key(key)

        if prefer == "metric":
            if key in self.metrics:
                return self.metrics[key]
            if key in self.live:
                return self.live[key]
            if key in self.params:
                return self.params[key]
            if key in CORE_FIELD_SET:
                return self.core.get(key)
            if san in self.metrics_san:
                return self.metrics_san[san]
            if san in self.live_san:
                return self.live_san[san]
            if san in self.params_san:
                return self.params_san[san]
            return None

        # Default lookup: non-empty core field -> params -> metrics -> live -> empty core
        if key in CORE_FIELD_SET:
            core_val = self.core.get(key)
            if core_val is not None and core_val != "" and core_val != []:
                return core_val
            if key in self.params:
                return self.params[key]
            if key in self.metrics:
                return self.metrics[key]
            if key in self.live:
                return self.live[key]
            return core_val

        if key in self.params:
            return self.params[key]
        if key in self.metrics:
            return self.metrics[key]
        if key in self.live:
            return self.live[key]
        if san in self.params_san:
            return self.params_san[san]
        if san in self.metrics_san:
            return self.metrics_san[san]
        if san in self.live_san:
            return self.live_san[san]
        return None


def _parse_where_expr(expr: str) -> tuple[str, str, str]:
    m = _WHERE_RE.match(expr)
    if not m:
        raise ValueError(
            f"Invalid where filter {expr!r}; expected key=val, key!=val, "
            "or numeric comparison (>, >=, <, <=)."
        )
    key, op, raw_val = m.group(1).strip(), m.group(2), m.group(3).strip()
    if not key:
        raise ValueError(f"Empty field name in where filter {expr!r}.")
    return key, op, raw_val


def _values_equal(actual: Any, raw_rhs: str, parsed_rhs: Any) -> bool:
    if raw_rhs == "":
        return actual is None or actual == "" or actual == []
    if actual is None:
        return raw_rhs.lower() in {"none", "null"}
    if isinstance(actual, list):
        if isinstance(parsed_rhs, list):
            return actual == parsed_rhs
        return any(
            _values_equal(item, raw_rhs, parsed_rhs) for item in actual
        )
    if isinstance(actual, bool):
        if isinstance(parsed_rhs, bool):
            return actual is parsed_rhs
        return str(actual).lower() == raw_rhs.lower()
    if _is_numeric(actual) and _is_numeric(parsed_rhs):
        return math.isclose(float(actual), float(parsed_rhs), rel_tol=1e-9, abs_tol=1e-12)
    return str(actual) == raw_rhs or str(actual) == str(parsed_rhs)


def _match_where(view: _ExpView, parsed_filters: list[tuple[str, str, str, Any]]) -> bool:
    for key, op, raw_rhs, parsed_rhs in parsed_filters:
        actual = view.get(key)
        if op in ("=", "=="):
            if not _values_equal(actual, raw_rhs, parsed_rhs):
                return False
        elif op == "!=":
            if _values_equal(actual, raw_rhs, parsed_rhs):
                return False
        else:
            lhs_num = _to_float(actual)
            rhs_num = _to_float(parsed_rhs if _is_numeric(parsed_rhs) else raw_rhs)
            if lhs_num is None or rhs_num is None:
                return False
            if op == ">" and not (lhs_num > rhs_num):
                return False
            if op == ">=" and not (lhs_num >= rhs_num):
                return False
            if op == "<" and not (lhs_num < rhs_num):
                return False
            if op == "<=" and not (lhs_num <= rhs_num):
                return False
    return True


def _sort_items_by_value(
    items: list[tuple[Any, Any]],
    *,
    desc: bool = False,
) -> list[Any]:
    """Sort ``(sort_value, payload)`` pairs with numeric awareness and None last."""
    numeric_items: list[tuple[float, int, Any]] = []
    text_items: list[tuple[str, str, int, Any]] = []
    missing_items: list[Any] = []

    for idx, (val, payload) in enumerate(items):
        if val is None or val == "" or val == "—":
            missing_items.append(payload)
            continue
        if _is_numeric(val):
            numeric_items.append((float(val), idx, payload))
        else:
            s = _fmt_scalar(val)
            text_items.append((s.lower(), s, idx, payload))

    numeric_items.sort(key=lambda t: t[0], reverse=desc)
    text_items.sort(key=lambda t: (t[0], t[1]), reverse=desc)

    ordered = [t[2] for t in numeric_items] + [t[3] for t in text_items] + missing_items
    return ordered


def _parse_val_specs(
    val_arg: str | None,
    views: list[_ExpView],
) -> list[tuple[str, str]]:
    """Parse ``val`` spec string into ``[(field, agg), ...]``."""
    raw_specs: list[str] = []
    if val_arg and val_arg.strip():
        raw_specs = [part.strip() for part in val_arg.split(",") if part.strip()]

    if not raw_specs:
        # Auto-pick the most common observed metric key; fallback to id:count.
        metric_counts: Counter[str] = Counter()
        for v in views:
            for k, mv in v.metrics.items():
                if mv is not None:
                    metric_counts[k] += 1
        if metric_counts:
            top_metric = sorted(metric_counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
            raw_specs = [top_metric]
        else:
            return [("id", "count")]

    specs: list[tuple[str, str]] = []
    for raw in raw_specs:
        if ":" in raw:
            field, agg = raw.rsplit(":", 1)
            field = field.strip()
            agg = agg.strip().lower()
            if not field:
                raise ValueError(f"Empty field name in val spec {raw!r}.")
            if agg not in SUPPORTED_AGGS:
                raise ValueError(
                    f"Unsupported aggregation {agg!r} in {raw!r}. "
                    f"Supported: {', '.join(sorted(SUPPORTED_AGGS))}."
                )
            specs.append((field, agg))
        else:
            field = raw.strip()
            observed = [
                v.get(field, prefer="metric")
                for v in views
                if v.get(field, prefer="metric") is not None
            ]
            default_agg = "mean_std" if (observed and all(_is_numeric(x) for x in observed)) else "last"
            specs.append((field, default_agg))
    return specs


def _aggregate_cell(
    cell_views: list[_ExpView],
    field: str,
    agg: str,
) -> dict[str, Any]:
    """Compute aggregate value, numeric value (for delta/sort), and sample count."""
    if agg == "count":
        if field in ("*", "id"):
            cnt = len(cell_views)
        else:
            cnt = sum(1 for v in cell_views if v.get(field, prefer="metric") is not None)
        return {"raw": cnt, "num": float(cnt), "n": cnt, "agg": agg}

    values = [v.get(field, prefer="metric") for v in cell_views]
    non_none = [x for x in values if x is not None]
    if not non_none:
        return {"raw": None, "num": None, "n": 0, "agg": agg}

    if agg == "last":
        last_val = non_none[-1]
        num = float(last_val) if _is_numeric(last_val) else None
        return {"raw": last_val, "num": num, "n": len(non_none), "agg": agg}

    nums = [float(x) for x in non_none if _is_numeric(x)]
    n = len(nums)
    if n == 0:
        return {"raw": None, "num": None, "n": 0, "agg": agg}

    if agg == "mean":
        m = statistics.fmean(nums)
        return {"raw": m, "num": m, "n": n, "agg": agg}
    if agg == "std":
        if n < 2:
            return {"raw": None, "num": None, "n": n, "agg": agg}
        sd = statistics.stdev(nums)
        return {"raw": sd, "num": sd, "n": n, "agg": agg}
    if agg == "mean_std":
        m = statistics.fmean(nums)
        sd = statistics.stdev(nums) if n >= 2 else None
        return {"raw": (m, sd), "num": m, "n": n, "agg": agg}
    if agg == "min":
        mn = min(nums)
        return {"raw": mn, "num": mn, "n": n, "agg": agg}
    if agg == "max":
        mx = max(nums)
        return {"raw": mx, "num": mx, "n": n, "agg": agg}
    if agg == "median":
        med = float(statistics.median(nums))
        return {"raw": med, "num": med, "n": n, "agg": agg}

    raise ValueError(f"Unsupported aggregation: {agg!r}")


def _format_agg_cell(cell: dict[str, Any], *, show_n: bool = False) -> Any:
    agg = cell["agg"]
    raw = cell["raw"]
    n = cell["n"]
    if raw is None:
        return "—"
    if agg == "mean_std":
        mean_val, sd_val = raw
        if sd_val is not None:
            scale = max(abs(mean_val), abs(sd_val))
            text = f"{_fmt_fixed(mean_val, scale=scale)} ± {_fmt_fixed(sd_val, scale=scale)}"
        else:
            text = _fmt_fixed(mean_val)
        if show_n:
            text = f"{text} (n={n})"
        return text
    if agg == "count":
        return int(raw)
    if show_n and _is_numeric(raw):
        return f"{_fmt_scalar(raw)} (n={n})"
    if isinstance(raw, float):
        return round(raw, 6)
    return raw


def _parse_delta_vs(delta_vs: str, row_fields: list[str]) -> dict[str, str]:
    pairs: dict[str, str] = {}
    parts = [p.strip() for p in delta_vs.split(",") if p.strip()]
    for part in parts:
        if "=" in part:
            k, v = part.split("=", 1)
            pairs[k.strip()] = v.strip()
        elif len(row_fields) == 1:
            pairs[row_fields[0]] = part
        else:
            raise ValueError(
                f"Invalid --delta-vs {delta_vs!r}; expected key=value matching row fields."
            )
    return pairs


def _key_display(val: Any) -> str:
    if val is None or val == "":
        return "—"
    return _fmt_scalar(val)


def _group_key_sort_tuple(key_tuple: tuple[Any, ...]) -> tuple[tuple[int, float, str], ...]:
    parts: list[tuple[int, float, str]] = []
    for item in key_tuple:
        if item is None or item == "" or item == "—":
            parts.append((2, 0.0, ""))
        elif _is_numeric(item):
            parts.append((0, float(item), ""))
        else:
            s = _fmt_scalar(item)
            parts.append((1, 0.0, s.lower()))
    return tuple(parts)


def query_table(
    root: Path,
    *,
    thread: str | None = None,
    status: str | None = None,
    tier: str | None = None,
    where: list[str] | None = None,
    include_invalidated: bool = False,
    rows: str | None = None,
    cols: str | None = None,
    val: str | None = None,
    delta_vs: str | None = None,
    sort: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Query experiments into a flat table or Excel-style pivot/aggregation table."""
    all_exps = list_experiments(Path(root))
    all_views = [_ExpView(exp) for exp in all_exps]

    status_set: set[str] | None = None
    if status and status.strip():
        status_set = {s.strip() for s in status.split(",") if s.strip()}

    tier_set: set[str] | None = None
    if tier and tier.strip():
        tier_set = {t.strip() for t in tier.split(",") if t.strip()}

    parsed_where: list[tuple[str, str, str, Any]] = []
    for expr in where or []:
        k, op, raw_rhs = _parse_where_expr(expr)
        parsed_where.append((k, op, raw_rhs, parse_kv_value(raw_rhs) if raw_rhs != "" else ""))

    explicit_invalidated = bool(status_set and "invalidated" in status_set)
    excluded_invalidated = 0
    filtered: list[_ExpView] = []

    for view in all_views:
        exp_status = str(view.core.get("status") or "")
        if exp_status == "invalidated" and not include_invalidated and not explicit_invalidated:
            excluded_invalidated += 1
            continue
        if thread and thread.strip():
            if str(view.core.get("thread") or "") != thread.strip():
                continue
        if status_set is not None and exp_status not in status_set:
            continue
        if tier_set is not None and str(view.core.get("tier") or "") not in tier_set:
            continue
        if parsed_where and not _match_where(view, parsed_where):
            continue
        filtered.append(view)

    warnings: list[str] = []
    meta: dict[str, Any] = {
        "mode": "pivot" if (rows and rows.strip()) else "flat",
        "total_experiments": len(all_views),
        "matched_experiments": len(filtered),
        "excluded_invalidated": excluded_invalidated,
    }

    # Mode 1: Flat table
    if not rows or not rows.strip():
        if cols and cols.strip():
            col_list = [c.strip() for c in cols.split(",") if c.strip()]
        else:
            col_list = ["id", "status", "thread", "title"]
            metric_counts: Counter[str] = Counter()
            live_counts: Counter[str] = Counter()
            for v in filtered:
                for k, mv in v.metrics.items():
                    if mv is not None:
                        metric_counts[k] += 1
                for k, lv in v.live.items():
                    if lv is not None:
                        live_counts[k] += 1
            extra_keys: list[str] = [
                k for k, _ in sorted(metric_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
            ]
            if not extra_keys:
                extra_keys = [
                    k for k, _ in sorted(live_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:4]
                ]
            for k in extra_keys:
                if k not in col_list:
                    col_list.append(k)

        working = list(filtered)
        if sort and sort.strip():
            sort_spec = sort.strip()
            desc = sort_spec.startswith("-")
            sort_col = sort_spec[1:] if desc else sort_spec
            paired = [(v.get(sort_col), v) for v in working]
            working = _sort_items_by_value(paired, desc=desc)

        if limit is not None and limit >= 0:
            working = working[:limit]

        out_rows: list[list[Any]] = []
        for v in working:
            row_vals = [v.get(col) for col in col_list]
            out_rows.append(row_vals)

        return {
            "headers": col_list,
            "rows": out_rows,
            "warnings": warnings,
            "meta": meta,
        }

    # Mode 2: Excel Pivot / Aggregation
    row_fields = [c.strip() for c in rows.split(",") if c.strip()]
    col_fields = [c.strip() for c in cols.split(",") if c.strip()] if (cols and cols.strip()) else []
    val_specs = _parse_val_specs(val, filtered)

    meta["row_fields"] = row_fields
    meta["col_fields"] = col_fields
    meta["val_specs"] = [f"{f}:{a}" for f, a in val_specs]

    row_groups: dict[tuple[Any, ...], list[_ExpView]] = defaultdict(list)
    col_keys_set: set[tuple[Any, ...]] = set()
    cell_groups: dict[tuple[tuple[Any, ...], tuple[Any, ...]], list[_ExpView]] = defaultdict(list)

    for v in filtered:
        rk = tuple(v.get(f) for f in row_fields)
        row_groups[rk].append(v)
        if col_fields:
            ck = tuple(v.get(f) for f in col_fields)
            col_keys_set.add(ck)
            cell_groups[(rk, ck)].append(v)
        else:
            cell_groups[(rk, ())].append(v)

    sorted_row_keys = sorted(row_groups.keys(), key=_group_key_sort_tuple)
    sorted_col_keys: list[tuple[Any, ...]] = (
        sorted(col_keys_set, key=_group_key_sort_tuple) if col_fields else [()]
    )

    # Compute every cell aggregate first so we can check uneven sample counts and deltas.
    computed: dict[tuple[tuple[Any, ...], tuple[Any, ...], int], dict[str, Any]] = {}
    spec_counts: dict[int, set[int]] = {idx: set() for idx in range(len(val_specs))}
    cell_count_summary: dict[str, int] = {}

    for rk in sorted_row_keys:
        for ck in sorted_col_keys:
            bucket = cell_groups.get((rk, ck), [])
            for s_idx, (v_field, v_agg) in enumerate(val_specs):
                cell = _aggregate_cell(bucket, v_field, v_agg)
                computed[(rk, ck, s_idx)] = cell
                if cell["n"] > 0:
                    spec_counts[s_idx].add(cell["n"])
                    rk_label = "/".join(_key_display(x) for x in rk)
                    ck_label = "/".join(_key_display(x) for x in ck) if ck else "_"
                    cell_count_summary[f"{rk_label}|{ck_label}|{v_field}"] = cell["n"]

    meta["cell_counts"] = cell_count_summary

    # Detect uneven sample counts per spec (especially for mean_std / mean / median).
    uneven_specs: set[int] = set()
    for s_idx, (v_field, v_agg) in enumerate(val_specs):
        ns = sorted(spec_counts[s_idx])
        if len(ns) > 1 and v_agg in {"mean_std", "mean", "std", "median"}:
            uneven_specs.add(s_idx)
            ns_str = ", ".join(f"n={n}" for n in ns)
            warnings.append(
                f"Uneven sample counts for '{v_field}' ({v_agg}): "
                f"cells vary ({ns_str}); compare with caution."
            )

    # Resolve delta_vs baseline row(s) if requested.
    delta_constraints: dict[str, str] | None = None
    baseline_map: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    baseline_rows_set: set[tuple[Any, ...]] = set()
    has_delta = False

    if delta_vs and delta_vs.strip():
        delta_constraints = _parse_delta_vs(delta_vs.strip(), row_fields)
        meta["delta_vs"] = delta_vs.strip()

        unknown_fields = [f for f in delta_constraints if f not in row_fields]
        if unknown_fields:
            warnings.append(
                f"delta_vs field(s) {', '.join(unknown_fields)} not in pivot rows ({', '.join(row_fields)})."
            )
        else:
            matching_baselines: list[tuple[Any, ...]] = []
            for rk in sorted_row_keys:
                row_dict = dict(zip(row_fields, rk))
                if all(
                    _values_equal(
                        row_dict[k],
                        raw_v,
                        parse_kv_value(raw_v) if raw_v != "" else "",
                    )
                    for k, raw_v in delta_constraints.items()
                ):
                    matching_baselines.append(rk)

            if not matching_baselines:
                warnings.append(
                    f"delta_vs baseline '{delta_vs.strip()}' not found in pivot rows."
                )
            elif len(matching_baselines) == 1:
                has_delta = True
                base_rk = matching_baselines[0]
                baseline_rows_set.add(base_rk)
                for rk in sorted_row_keys:
                    baseline_map[rk] = base_rk
            else:
                # Match each row against the baseline sharing identical non-constrained row fields.
                has_delta = True
                free_indices = [
                    i for i, f in enumerate(row_fields) if f not in delta_constraints
                ]
                by_free: dict[tuple[Any, ...], tuple[Any, ...]] = {}
                for brk in matching_baselines:
                    free_key = tuple(brk[i] for i in free_indices)
                    by_free.setdefault(free_key, brk)
                    baseline_rows_set.add(brk)
                for rk in sorted_row_keys:
                    free_key = tuple(rk[i] for i in free_indices)
                    if free_key in by_free:
                        baseline_map[rk] = by_free[free_key]

    # Build column descriptors and headers.
    headers: list[str] = list(row_fields)
    include_row_n_col = not col_fields
    if include_row_n_col:
        headers.append("n")

    col_descriptors: list[tuple[tuple[Any, ...], int, str]] = []
    for ck in sorted_col_keys:
        ck_label = " / ".join(_key_display(x) for x in ck) if col_fields else ""
        for s_idx, (v_field, v_agg) in enumerate(val_specs):
            if col_fields:
                if len(val_specs) == 1:
                    col_header = ck_label
                else:
                    col_header = f"{ck_label} | {v_field} ({v_agg})"
            else:
                col_header = f"{v_field} ({v_agg})"
            col_descriptors.append((ck, s_idx, col_header))
            headers.append(col_header)
            if has_delta:
                headers.append(f"Δ {col_header}")

    # Assemble pivot rows + parallel numeric sort keys for accurate sorting.
    assembled: list[tuple[list[Any], dict[str, Any]]] = []
    for rk in sorted_row_keys:
        row_out: list[Any] = [_key_display(x) for x in rk]
        sort_lookup: dict[str, Any] = {
            f: rk[i] for i, f in enumerate(row_fields)
        }
        if include_row_n_col:
            row_count = len(row_groups[rk])
            row_out.append(row_count)
            sort_lookup["n"] = row_count

        base_rk = baseline_map.get(rk)
        for ck, s_idx, col_header in col_descriptors:
            cell = computed[(rk, ck, s_idx)]
            v_field, v_agg = val_specs[s_idx]
            show_n = s_idx in uneven_specs and (v_agg == "mean_std" or bool(col_fields))
            formatted_cell = _format_agg_cell(cell, show_n=show_n)
            row_out.append(formatted_cell)
            sort_val = cell["num"] if cell["num"] is not None else cell["raw"]
            sort_lookup[col_header] = sort_val
            if not col_fields:
                sort_lookup.setdefault(v_field, sort_val)

            if has_delta:
                delta_header = f"Δ {col_header}"
                if base_rk is None or rk in baseline_rows_set:
                    row_out.append("—")
                    sort_lookup[delta_header] = None
                else:
                    base_cell = computed.get((base_rk, ck, s_idx))
                    if (
                        base_cell is not None
                        and base_cell["num"] is not None
                        and cell["num"] is not None
                    ):
                        diff = cell["num"] - base_cell["num"]
                        row_out.append(_fmt_delta(diff))
                        sort_lookup[delta_header] = diff
                    else:
                        row_out.append("—")
                        sort_lookup[delta_header] = None

        assembled.append((row_out, sort_lookup))

    if sort and sort.strip():
        sort_spec = sort.strip()
        desc = sort_spec.startswith("-")
        sort_col = sort_spec[1:] if desc else sort_spec
        paired = [(sl.get(sort_col), row_out) for row_out, sl in assembled]
        out_pivot_rows = _sort_items_by_value(paired, desc=desc)
    else:
        out_pivot_rows = [row_out for row_out, _ in assembled]

    if limit is not None and limit >= 0:
        out_pivot_rows = out_pivot_rows[:limit]

    return {
        "headers": headers,
        "rows": out_pivot_rows,
        "warnings": warnings,
        "meta": meta,
    }


def _escape_md(text: str) -> str:
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\r\n", " ").replace("\n", " ")


def _escape_latex(text: str) -> str:
    # Escape LaTeX specials first, then turn Unicode math symbols into safe TeX.
    replacements = [
        ("\\", r"\textbackslash{}"),
        ("&", r"\&"),
        ("%", r"\%"),
        ("$", r"\$"),
        ("#", r"\#"),
        ("_", r"\_"),
        ("{", r"\{"),
        ("}", r"\}"),
        ("~", r"\textasciitilde{}"),
        ("^", r"\textasciicircum{}"),
    ]
    out = text.replace("\r\n", " ").replace("\n", " ")
    for old, new in replacements:
        out = out.replace(old, new)
    out = out.replace("±", r"$\pm$")
    out = out.replace("Δ", r"$\Delta$")
    out = out.replace("—", "---")
    return out


def format_table(result: dict[str, Any], fmt: str = "md") -> str:
    """Format a ``query_table`` result dict as ``md``, ``csv``, ``latex``, or ``json``."""
    fmt_norm = (fmt or "md").strip().lower()
    headers = [str(h) for h in result.get("headers", [])]
    rows = result.get("rows", [])
    warnings = [str(w) for w in result.get("warnings", [])]

    if fmt_norm == "json":
        return json.dumps(result, indent=2, ensure_ascii=False, default=str)

    if fmt_norm == "csv":
        buf = io.StringIO(newline="")
        writer = csv.writer(buf, lineterminator="\n")
        if headers:
            writer.writerow(headers)
        for row in rows:
            writer.writerow(["" if v is None else _fmt_scalar(v) for v in row])
        return buf.getvalue().rstrip("\n")

    if fmt_norm == "md":
        if not headers:
            lines = ["(no results)"]
        else:
            str_headers = [_escape_md(h) for h in headers]
            str_rows = [
                [_escape_md(_fmt_scalar(v)) for v in row]
                for row in rows
            ]
            widths = [len(h) for h in str_headers]
            for srow in str_rows:
                for i, cell in enumerate(srow):
                    if i < len(widths) and len(cell) > widths[i]:
                        widths[i] = len(cell)
            widths = [max(w, 3) for w in widths]

            def _fmt_row(cells: list[str]) -> str:
                padded = [
                    (cells[i] if i < len(cells) else "").ljust(widths[i])
                    for i in range(len(widths))
                ]
                return "| " + " | ".join(padded) + " |"

            lines = [
                _fmt_row(str_headers),
                "| " + " | ".join("-" * w for w in widths) + " |",
            ]
            for srow in str_rows:
                lines.append(_fmt_row(srow))

        if warnings:
            lines.append("")
            for w in warnings:
                lines.append(f"Warning: {w}")
        return "\n".join(lines)

    if fmt_norm == "latex":
        lines: list[str] = []
        for w in warnings:
            lines.append(f"% Warning: {w}")

        if not headers:
            lines.append("% (no results)")
            return "\n".join(lines)

        col_align = []
        for i in range(len(headers)):
            col_vals = [row[i] for row in rows if i < len(row) and row[i] is not None]
            is_num_col = bool(col_vals) and all(
                _is_numeric(v)
                or (
                    isinstance(v, str)
                    and (
                        "±" in v
                        or v.startswith(("+", "-"))
                        or v == "—"
                    )
                )
                for v in col_vals
            )
            col_align.append("r" if (i > 0 and is_num_col) else "l")

        lines.append(r"\begin{tabular}{" + "".join(col_align) + "}")
        lines.append(r"\toprule")
        lines.append(" & ".join(_escape_latex(h) for h in headers) + r" \\")
        lines.append(r"\midrule")
        for row in rows:
            cells = [
                _escape_latex(_fmt_scalar(row[i] if i < len(row) else None))
                for i in range(len(headers))
            ]
            lines.append(" & ".join(cells) + r" \\")
        lines.append(r"\bottomrule")
        lines.append(r"\end{tabular}")
        return "\n".join(lines)

    raise ValueError(f"Unsupported format {fmt!r}; expected one of: md, csv, latex, json.")


def _brief_metrics_str(exp: dict[str, Any], max_items: int = 3) -> str:
    metrics = exp.get("metrics") if isinstance(exp.get("metrics"), dict) else {}
    flat = flatten_dict(metrics)
    if not flat:
        live = exp.get("live") if isinstance(exp.get("live"), dict) else {}
        flat = flatten_dict(live)
        prefix = "live:"
    else:
        prefix = ""
    if not flat:
        return ""
    parts = [f"{prefix}{k}={_fmt_scalar(v)}" for k, v in sorted(flat.items())[:max_items]]
    return ", ".join(parts)


def _format_exp_line(exp: dict[str, Any], *, include_thread: bool = True) -> str:
    exp_id = str(exp.get("id") or "?")
    status = str(exp.get("status") or "idea")
    tier = str(exp.get("tier") or "")
    thread = str(exp.get("thread") or "")
    title = str(exp.get("title") or "")
    verdict = str(exp.get("verdict") or "")

    status_tag = "[INVALIDATED]" if status == "invalidated" else f"[{status}]"
    tier_tag = f" ({tier})" if tier else ""
    thread_tag = f" [{thread}]" if (include_thread and thread) else ""

    extras: list[str] = []
    if status == "invalidated":
        reason = str(exp.get("invalidated_reason") or "").strip()
        sup = str(exp.get("superseded_by") or "").strip()
        inv_parts = []
        if reason:
            inv_parts.append(f"reason: {reason}")
        if sup:
            inv_parts.append(f"superseded by {sup}")
        if inv_parts:
            extras.append("; ".join(inv_parts))
    else:
        m_str = _brief_metrics_str(exp)
        if m_str:
            extras.append(m_str)
        if verdict:
            extras.append(f"verdict={verdict}")

    suffix = f"  | {' | '.join(extras)}" if extras else ""
    return f"{exp_id} {status_tag}{tier_tag}{thread_tag} {title}{suffix}"


def _format_list_date(experiments: list[dict[str, Any]]) -> str:
    if not experiments:
        return "(no experiments)"

    def _date_sort_key(exp: dict[str, Any]) -> tuple[str, int, str]:
        ts = str(exp.get("updated_at") or exp.get("created_at") or "")
        _, num, eid = _exp_sort_key(exp)
        return (ts, num, eid)

    ordered = sorted(experiments, key=_date_sort_key, reverse=True)
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    order_dates: list[str] = []
    for exp in ordered:
        ts = str(exp.get("updated_at") or exp.get("created_at") or "")
        day = ts[:10] if len(ts) >= 10 else "unknown-date"
        if day not in grouped:
            order_dates.append(day)
        grouped[day].append(exp)

    lines: list[str] = []
    for day in order_dates:
        lines.append(f"## {day}")
        for exp in grouped[day]:
            lines.append(f"  {_format_exp_line(exp)}")
    return "\n".join(lines)


def _format_list_topic(experiments: list[dict[str, Any]]) -> str:
    if not experiments:
        return "(no experiments)"

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for exp in sorted(experiments, key=_exp_sort_key):
        topic = str(exp.get("thread") or "").strip() or "(unthreaded)"
        grouped[topic].append(exp)

    topics = sorted(k for k in grouped if k != "(unthreaded)")
    if "(unthreaded)" in grouped:
        topics.append("(unthreaded)")

    lines: list[str] = []
    for topic in topics:
        exps = grouped[topic]
        counts = Counter(str(e.get("status") or "idea") for e in exps)
        summary = ", ".join(f"{c} {s}" for s, c in sorted(counts.items()))
        lines.append(f"## {topic} ({len(exps)} runs: {summary})")
        for exp in exps:
            lines.append(f"  {_format_exp_line(exp, include_thread=False)}")
    return "\n".join(lines)


def _format_list_id(experiments: list[dict[str, Any]]) -> str:
    if not experiments:
        return "(no experiments)"
    ordered = sorted(experiments, key=_exp_sort_key)
    return "\n".join(_format_exp_line(exp) for exp in ordered)


def _format_list_tree(experiments: list[dict[str, Any]]) -> str:
    if not experiments:
        return "(no experiments)"

    ordered = sorted(experiments, key=_exp_sort_key)
    by_id: dict[str, dict[str, Any]] = {str(e.get("id") or ""): e for e in ordered}
    children: dict[str, list[dict[str, Any]]] = defaultdict(list)
    roots: list[dict[str, Any]] = []

    for exp in ordered:
        exp_id = str(exp.get("id") or "")
        raw_parent = str(exp.get("parent") or "").strip()
        parent_id = normalize_exp_id(raw_parent) if raw_parent else ""
        if parent_id and parent_id in by_id and parent_id != exp_id:
            children[parent_id].append(exp)
        else:
            roots.append(exp)

    lines: list[str] = []
    visited: set[str] = set()

    def _render_node(exp: dict[str, Any], prefix: str, is_last: bool, is_root: bool) -> None:
        exp_id = str(exp.get("id") or "")
        if exp_id in visited:
            return
        visited.add(exp_id)

        raw_parent = str(exp.get("parent") or "").strip()
        parent_id = normalize_exp_id(raw_parent) if raw_parent else ""
        orphan_note = ""
        if is_root and parent_id and parent_id not in by_id:
            orphan_note = f" (parent: {parent_id})"

        line = _format_exp_line(exp) + orphan_note
        if is_root:
            lines.append(line)
            child_prefix = ""
        else:
            connector = "`-- " if is_last else "|-- "
            lines.append(f"{prefix}{connector}{line}")
            child_prefix = prefix + ("    " if is_last else "|   ")

        kids = [c for c in children.get(exp_id, []) if str(c.get("id") or "") not in visited]
        for idx, kid in enumerate(kids):
            _render_node(kid, child_prefix, idx == len(kids) - 1, False)

    for root_exp in roots:
        _render_node(root_exp, "", True, True)

    # Render any cycle members that were not reachable from roots.
    for exp in ordered:
        exp_id = str(exp.get("id") or "")
        if exp_id not in visited:
            _render_node(exp, "", True, True)

    return "\n".join(lines)


def _norm_path_str(p: str) -> str:
    if not p:
        return ""
    try:
        return str(Path(p).resolve())
    except OSError:
        return p


def _format_list_worktrees(
    experiments: list[dict[str, Any]],
    worktrees: list[dict[str, Any]] | None = None,
) -> str:
    wts = list(worktrees or [])
    by_wt_path: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_branch: dict[str, list[dict[str, Any]]] = defaultdict(list)
    unmatched: list[dict[str, Any]] = []

    wt_path_map: dict[str, dict[str, Any]] = {}
    wt_branch_map: dict[str, str] = {}
    for wt in wts:
        norm = _norm_path_str(str(wt.get("path") or ""))
        wt_path_map[norm] = wt
        branch = str(wt.get("branch") or "")
        if branch and branch not in wt_branch_map:
            wt_branch_map[branch] = norm

    for exp in sorted(experiments, key=_exp_sort_key):
        git_info = exp.get("git") if isinstance(exp.get("git"), dict) else {}
        wt_str = str(exp.get("worktree") or git_info.get("worktree") or git_info.get("toplevel") or "")
        branch_str = str(exp.get("branch") or git_info.get("branch") or "")
        norm_wt = _norm_path_str(wt_str) if wt_str else ""

        if norm_wt and norm_wt in wt_path_map:
            by_wt_path[norm_wt].append(exp)
        elif not norm_wt and branch_str and branch_str in wt_branch_map:
            by_wt_path[wt_branch_map[branch_str]].append(exp)
        elif norm_wt:
            by_branch[wt_str].append(exp)
        else:
            unmatched.append(exp)

    if not wts and not by_branch and not unmatched:
        return "No git worktrees detected."

    lines: list[str] = []
    if wts:
        for wt in wts:
            raw_path = str(wt.get("path") or "")
            norm = _norm_path_str(raw_path)
            branch = str(wt.get("branch") or "(detached)")
            head = str(wt.get("head") or "")[:8]
            is_main = bool(wt.get("is_main"))
            is_prunable = bool(wt.get("prunable"))
            tags: list[str] = []
            if is_main:
                tags.append("[MAIN]")
            if is_prunable:
                tags.append("[prunable]")
            tag = (" ".join(tags) + " ") if tags else ""
            exps = by_wt_path.get(norm, [])
            active = [e for e in exps if e.get("status") in ("running", "planned")]
            counts = Counter(str(e.get("status") or "idea") for e in exps)
            if exps:
                summary = ", ".join(f"{c} {s}" for s, c in sorted(counts.items()))
            else:
                summary = "quiet (0 runs)"
            head_part = f", {head}" if head else ""
            lines.append(f"{tag}{raw_path} ({branch}{head_part}) -- {summary}")
            for exp in active:
                lines.append(f"  * {_format_exp_line(exp)}")
            for exp in exps:
                if exp not in active:
                    lines.append(f"    {_format_exp_line(exp)}")
    else:
        lines.append("No git worktrees detected.")

    if by_branch:
        lines.append("")
        lines.append("## Historical / Missing Worktrees")
        for wt_str, exps in sorted(by_branch.items()):
            lines.append(f"{wt_str} ({len(exps)} runs)")
            for exp in exps:
                lines.append(f"  {_format_exp_line(exp)}")

    if unmatched:
        lines.append("")
        lines.append("## Runs Without Recorded Worktree")
        for exp in unmatched:
            lines.append(f"  {_format_exp_line(exp)}")

    return "\n".join(lines)


def format_list(
    experiments: list[dict[str, Any]],
    by: str = "date",
    worktrees: list[dict[str, Any]] | None = None,
) -> str:
    """Format a list of experiments by ``date``, ``topic``/``thread``, ``id``, ``tree``, or ``worktrees``."""
    mode = (by or "date").strip().lower()
    if mode == "date":
        return _format_list_date(experiments)
    if mode in ("topic", "thread"):
        return _format_list_topic(experiments)
    if mode == "id":
        return _format_list_id(experiments)
    if mode == "tree":
        return _format_list_tree(experiments)
    if mode == "worktrees":
        return _format_list_worktrees(experiments, worktrees=worktrees)
    raise ValueError(
        f"Unsupported list view {by!r}; expected one of: date, topic, thread, id, tree, worktrees."
    )
