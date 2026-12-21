"""Thin bridge invoking the Lean 4 verified native binary `ledger-core`.

The Lean 4 binary (`lean/.lake/build/bin/ledger-core`) is the single source of truth
for pricing catalog validation/resolution, ledger reduction, and coverage audits.
Local collector paths on contributor Macs never import or invoke this binary.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from .common import REPO_ROOT

DEFAULT_CORE_BIN = REPO_ROOT / "lean" / ".lake" / "build" / "bin" / "ledger-core"


class CoreBinaryError(RuntimeError):
    """Raised when the Lean 4 ledger-core binary returns a validation or runtime error."""


def resolve_core_bin() -> Path:
    override = os.environ.get("AI_USAGE_LEDGER_CORE_BIN", "").strip()
    candidate = Path(override).expanduser() if override else DEFAULT_CORE_BIN
    if not candidate.is_file():
        raise CoreBinaryError(
            f"Lean 4 ledger-core binary not found at {candidate}. "
            "Build it with: (cd lean && lake build)"
        )
    return candidate


def run_core(
    subcommand: str,
    args: list[str],
    *,
    stdin_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute `ledger-core <subcommand> ...` and parse its JSON stdout."""
    binary = resolve_core_bin()
    stdin_text = (
        json.dumps(stdin_payload, ensure_ascii=False, allow_nan=False)
        if stdin_payload is not None
        else None
    )
    proc = subprocess.run(
        [str(binary), subcommand, *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        err_text = (proc.stderr or proc.stdout).strip()
        try:
            parsed_err = json.loads(err_text)
            if isinstance(parsed_err, dict) and isinstance(parsed_err.get("error"), str):
                raise CoreBinaryError(parsed_err["error"])
        except json.JSONDecodeError:
            pass
        raise CoreBinaryError(err_text or f"ledger-core {subcommand} failed (exit {proc.returncode})")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise CoreBinaryError(f"invalid JSON from ledger-core {subcommand}: {exc}") from exc
    if not isinstance(data, dict):
        raise CoreBinaryError(f"unexpected non-object output from ledger-core {subcommand}")
    return data
