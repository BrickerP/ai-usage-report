"""Deterministic ledger reducer delegating directly to the Lean 4 verified core.

All accounting, effective-dated pricing, external-quota anchoring, source freshness,
and audit completeness logic executes inside `lean/.lake/build/bin/ledger-core`,
whose invariants are machine-checked by Lean 4 at compile time.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .common import DEFAULT_TZ, PRICING_DATA_DIR
from .core_bin import CoreBinaryError, run_core


def reduce_ledger(
    data_dir: Path,
    pricing_dir: Path = PRICING_DATA_DIR,
    *,
    timezone: str = DEFAULT_TZ,
    generated_at: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Reduce durable source ledgers into ``(public_ledger, pricing_audit)`` via Lean 4."""
    args = [
        "--data-dir",
        str(Path(data_dir)),
        "--pricing-dir",
        str(Path(pricing_dir)),
        "--timezone",
        timezone,
    ]
    if generated_at:
        args.extend(["--generated-at", generated_at])
    try:
        result = run_core("reduce", args)
    except CoreBinaryError as exc:
        raise ValueError(str(exc)) from exc
    return result["ledger"], result["audit"]
