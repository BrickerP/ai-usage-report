from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import collect
from ledger import pricing as ledger
from ledger.core_bin import CoreBinaryError, resolve_core_bin, run_core
from ledger.reducer import reduce_ledger


class LeanCoreContractTests(unittest.TestCase):
    def test_lean_binary_rejects_duplicate_json_keys_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "pricing"
            shutil.copytree(ledger.DEFAULT_DATA_DIR, pdir)
            with (pdir / "rates.jsonl").open("a", encoding="utf-8") as handle:
                handle.write('{"schema":1,"schema":1,"model":"dup"}\n')
            with self.assertRaisesRegex(ledger.PricingLedgerError, "duplicate JSON key"):
                ledger.load_catalog(pdir)

    def test_lean_binary_rejects_reasoning_exceeding_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            (data_dir / "machines").mkdir(parents=True)
            (data_dir / "machines" / "m1.json").write_text(json.dumps({
                "schema_version": 5, "machine_id": "m1", "hostname": "m1.local",
                "timezone": "Asia/Shanghai", "collected_at": "2026-12-21T12:00:00+08:00",
                "retired": False,
                "codex": {
                    "mutable_from": "2026-12-20", "scan_complete": True, "scan_errors": {},
                    "daily": [{
                        "date": "2026-12-21",
                        "models": [{"model": "gpt-6.2-sol", "input": 100, "output": 50, "cache_read": 0, "cache_write": 0, "reasoning": 99}],
                    }],
                },
                "external": {},
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "reasoning exceeds output"):
                reduce_ledger(data_dir, ledger.DEFAULT_DATA_DIR)

    def test_missing_core_binary_raises_actionable_error_on_reduce(self) -> None:
        with mock.patch.dict(os.environ, {"AI_USAGE_LEDGER_CORE_BIN": "/nonexistent/ledger-core"}):
            with self.assertRaisesRegex(CoreBinaryError, "lake build"):
                resolve_core_bin()

    def test_local_collector_works_without_lean_binary_for_contributor_macs(self) -> None:
        """Contributor Macs (e.g. M3) run `collect.py local` using pure Python without elan/Lean."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            home = root / "home"
            home.mkdir()
            with mock.patch.dict(os.environ, {"AI_USAGE_LEDGER_CORE_BIN": "/nonexistent/ledger-core"}):
                rc = collect.main([
                    "local",
                    "--machine-id", "m3-test",
                    "--hostname", "m3-test.local",
                    "--home", str(home),
                    "--data-dir", str(data_dir),
                    "--skip-external",
                ])
            self.assertEqual(rc, 0)
            stored = json.loads((data_dir / "machines" / "m3-test.json").read_text(encoding="utf-8"))
            self.assertEqual(stored["machine_id"], "m3-test")
            self.assertTrue(stored["codex"]["scan_complete"])
            self.assertTrue(stored["antigravity"]["scan_complete"])

    def test_validate_subcommand_matches_live_catalog_digest(self) -> None:
        res = run_core("validate", ["--pricing-dir", str(ledger.DEFAULT_DATA_DIR)])
        self.assertEqual(res["status"], "ok")
        self.assertTrue(res["catalogVersion"].startswith("ledger-"))
        self.assertEqual(len(res["ledgerDigest"]), 64)


if __name__ == "__main__":
    unittest.main()
