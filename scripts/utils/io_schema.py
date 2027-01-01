"""Contract validation, exit codes, and atomic JSON writers for cyclical-jp."""

from __future__ import annotations

import json
import math
import os
import tempfile
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_CONFIG = 10
EXIT_COLLECT = 20
EXIT_PARTIAL = 30


class ContractError(ValueError):
    """Raised when configuration or output JSON violates SPEC contracts."""


def _reject_non_finite_numbers(obj: Any, path: str = "$") -> None:
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            raise ContractError(f"non-finite float at {path}: {obj}")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _reject_non_finite_numbers(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, v in enumerate(obj):
            _reject_non_finite_numbers(v, f"{path}[{idx}]")


def load_and_validate_config(path: Path) -> dict[str, Any]:
    """Load config/jp_sectors.json and verify sector trigger weights."""
    if not path.exists():
        raise ContractError(f"missing config file: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))

    for key in ("benchmark", "external_sources", "scoring", "sectors"):
        if key not in data:
            raise ContractError(f"config missing required key: {key}")

    weights = data["scoring"].get("weights", {})
    total_weight = sum(int(weights.get(k, 0)) for k in ("rrg_flow", "trigger_macro", "valuation_pbr", "external_cycle"))
    if total_weight != 100:
        raise ContractError(f"scoring weights must sum to 100, got {total_weight}")

    sectors = data["sectors"]
    if not isinstance(sectors, list) or len(sectors) == 0:
        raise ContractError("sectors must be a non-empty list")

    for sec in sectors:
        triggers = sec.get("triggers", [])
        if not triggers:
            raise ContractError(f"sector {sec.get('id')} has no triggers")
        w_sum = sum(float(t.get("weight", 0.0)) for t in triggers)
        if not math.isclose(w_sum, 1.0, rel_tol=0.0, abs_tol=1e-6):
            raise ContractError(f"sector {sec.get('id')} trigger weights sum={w_sum}, expected 1.0")
        for t in triggers:
            if t.get("direction") not in ("up", "down"):
                raise ContractError(f"invalid trigger direction in {sec.get('id')}: {t.get('direction')}")
    return data


def validate_dashboard_json(payload: dict[str, Any], max_bytes: int = 51200) -> None:
    """Validate dashboard.json schema, score sum invariants, NaN absence, and byte size."""
    _reject_non_finite_numbers(payload)

    for key in ("meta", "macro_bar", "sectors"):
        if key not in payload:
            raise ContractError(f"dashboard missing required key: {key}")

    status = payload["meta"].get("data_status", {})
    for req in ("jquants_ok", "mof_stale_days", "fred_stale_days", "yfinance_missing", "fallback_used"):
        if req not in status:
            raise ContractError(f"data_status missing required key: {req}")

    sectors = payload["sectors"]
    if not isinstance(sectors, list) or len(sectors) == 0:
        raise ContractError("dashboard sectors must be a non-empty list")

    for sec in sectors:
        breakdown = sec.get("breakdown", {})
        expected_sum = sum(int(breakdown.get(k, -1)) for k in ("rrg_flow", "trigger_macro", "valuation_pbr", "external_cycle"))
        total = int(sec.get("total_score", -1))
        if total != expected_sum or not (0 <= total <= 100):
            raise ContractError(f"score mismatch in {sec.get('id')}: total={total}, sum={expected_sum}")

    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(encoded) > max_bytes:
        raise ContractError(f"dashboard.json size {len(encoded)} exceeds limit {max_bytes}")


def validate_history_stats_json(payload: dict[str, Any]) -> None:
    """Validate history_stats.json schema and NaN absence."""
    _reject_non_finite_numbers(payload)
    for key in ("meta", "macro_regimes", "sector_backtest"):
        if key not in payload:
            raise ContractError(f"history_stats missing required key: {key}")


def atomic_write_json(path: Path, payload: dict[str, Any], allow_nan: bool = False) -> None:
    """Atomically write JSON after strict non-finite number check."""
    if not allow_nan:
        _reject_non_finite_numbers(payload)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=allow_nan)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise

