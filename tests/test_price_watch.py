from __future__ import annotations

import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from ledger import pricing as ledger
import price_watch as watch

OPENAI_SAMPLE = """# Pricing

### Standard pricing data

| Model | Short context input | Short context output | Short context cached input | Short context 30m write | Short context 12h write | Long context input |
| --- | --- | --- | --- | --- | --- | --- |
| gpt-6.2-sol | $3.00 | $12.00 | $0.30 | $3.00 | $6.00 | $6.00 |
| gpt-5.5 (<272K context length) | $5.00 | $30.00 | $0.50 | - | - | $10.00 |

| Model | Input | Output | Cached input |
| --- | --- | --- | --- |
| gpt-5.4-mini | $0.75 | $4.50 | $0.075 |

### Fast pricing data

| Model | Short context input | Short context output | Short context cached input | Short context 30m write |
| --- | --- | --- | --- | --- |
| gpt-6.2-sol | $6.00 | $24.00 | $0.60 | $6.00 |
"""

ANTHROPIC_SAMPLE = """---
title: Pricing
---

## Model pricing

| Model | Base input tokens | 5m cache writes | 1h cache writes | Cache hits and refreshes | Output tokens |
| :---- | :---- | :---- | :---- | :---- | :---- |
| Claude Sonnet 5.5 | $2 / MTok | $2.50 / MTok | $4 / MTok | $0.10 / MTok<sup>2</sup> | $10 / MTok |
| Claude Opus 4 ([retired, except somewhere](https://example.com)) | $15 / MTok | $18.75 / MTok | $30 / MTok | $1.50 / MTok | $75 / MTok |

## Cloud platform pricing

| Model | Base input tokens | 5m cache writes | 1h cache writes | Cache hits and refreshes | Output tokens |
| --- | --- | --- | --- | --- | --- |
| Claude Should Ignore | $99 / MTok | $99 / MTok | $99 / MTok | $99 / MTok | $99 / MTok |
"""


class ParserTests(unittest.TestCase):
    def test_openai_parses_only_standard_short_context_table(self) -> None:
        parsed = watch.parse_openai(OPENAI_SAMPLE)
        self.assertEqual(parsed["gpt-6.2-sol"]["rates_per_million"], {"input": 3.0, "output": 12.0, "cache_read": 0.3, "cache_create": 3.0})
        self.assertEqual(parsed["gpt-5.4-mini"]["rates_per_million"], {"input": 0.75, "output": 4.5, "cache_read": 0.075})
        self.assertEqual(parsed["gpt-5.5"]["rates_per_million"], {"input": 5.0, "output": 30.0, "cache_read": 0.5})

    def test_anthropic_parses_first_party_model_table_and_skips_retired(self) -> None:
        parsed = watch.parse_anthropic(ANTHROPIC_SAMPLE)
        self.assertEqual(list(parsed), ["claude-sonnet-5-5"])
        self.assertEqual(parsed["claude-sonnet-5-5"]["rates_per_million"], {"input": 2.0, "output": 10.0, "cache_read": 0.1, "cache_create": 2.5})

    def test_missing_expected_table_fails_closed(self) -> None:
        with self.assertRaisesRegex(ledger.PricingLedgerError, "Standard pricing table"):
            watch.parse_openai("# Pricing\n\nNo tables here")
        with self.assertRaisesRegex(ledger.PricingLedgerError, "Model pricing table"):
            watch.parse_anthropic("## Other\n| x | y |")


class WatcherApplyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.data = root / "pricing"
        shutil.copytree(ledger.DEFAULT_DATA_DIR, self.data)
        self.fixtures = root / "fixtures"
        self.fixtures.mkdir()
        (self.fixtures / "openai.md").write_text(
            OPENAI_SAMPLE.replace("| gpt-5.5 (<272K context length) | $5.00 | $30.00 | $0.50 | - | - | $10.00 |\n", "")
            .replace("| gpt-5.4-mini | $0.75 | $4.50 | $0.075 |\n", "| brand-new-used | $1.00 | $2.00 | $0.10 |\n"),
            encoding="utf-8",
        )
        (self.fixtures / "anthropic.md").write_text(ANTHROPIC_SAMPLE, encoding="utf-8")
        self.usage = root / "usage.json"
        self.usage.write_text(
            json.dumps({"generatedAt": "2027-01-08T00:00:00Z", "days": [{"date": "2026-12-10", "models": [{"name": "brand-new-used", "tokens": 100}, {"name": "gpt-6.2-sol", "tokens": 100}]}]}),
            encoding="utf-8",
        )

    def run_watch(self, *extra: str) -> dict:
        out = io.StringIO()
        with redirect_stdout(out):
            code = watch.main(["--fixture-dir", str(self.fixtures), "--data-dir", str(self.data), "--usage", str(self.usage), "--as-of", "2027-01-08", *extra])
        self.assertEqual(code, 0)
        return json.loads(out.getvalue())

    def test_apply_appends_change_and_new_unpriced_model_then_is_idempotent(self) -> None:
        before = (self.data / "rates.jsonl").read_bytes()
        report = self.run_watch("--apply")
        self.assertEqual(report["status"], "updated")
        changes = {item["model"]: item for item in report["changes"]}
        self.assertEqual(set(changes), {"gpt-6.2-sol", "brand-new-used"})
        self.assertEqual(changes["gpt-6.2-sol"]["action"], "update")
        self.assertEqual(changes["gpt-6.2-sol"]["effective_from"], "2027-01-08")
        self.assertEqual(changes["gpt-6.2-sol"]["differences"]["input"], {"old": 2.0, "new": 3.0})
        self.assertEqual(changes["brand-new-used"]["action"], "add")
        self.assertEqual(changes["brand-new-used"]["effective_from"], "2026-12-10")
        self.assertIn("claude-sonnet-5-5", report["unchanged"])
        after = (self.data / "rates.jsonl").read_bytes()
        self.assertTrue(after.startswith(before))
        self.assertEqual(after[len(before):].count(b"\n"), 2)
        catalog = ledger.load_catalog(self.data)
        self.assertAlmostEqual(catalog.resolve_entry("gpt-6.2-sol", "2027-01-07")["input"], 2e-6)
        self.assertAlmostEqual(catalog.resolve_entry("gpt-6.2-sol", "2027-01-08")["input"], 3e-6)
        self.assertAlmostEqual(catalog.resolve_entry("brand-new-used", "2026-12-10")["output"], 2e-6)
        again = self.run_watch("--apply")
        self.assertEqual(again["status"], "unchanged")
        self.assertEqual(again["changes"], [])
        self.assertEqual((self.data / "rates.jsonl").read_bytes(), after)

    def test_dry_run_reports_but_writes_nothing(self) -> None:
        before = (self.data / "rates.jsonl").read_bytes()
        report = self.run_watch()
        self.assertEqual(report["mode"], "dry-run")
        self.assertEqual(len(report["changes"]), 2)
        self.assertEqual(report["applied"], [])
        self.assertEqual((self.data / "rates.jsonl").read_bytes(), before)

    def test_defaults_to_repo_data_directory_without_usage_flag(self) -> None:
        repo = Path(self._tmp.name) / "repo"
        (repo / "data" / "machines").mkdir(parents=True)
        (repo / "data" / "machines" / "m1.json").write_text(json.dumps({
            "schema_version": 5, "machine_id": "m1", "hostname": "m1.local",
            "timezone": "Asia/Shanghai", "collected_at": "2026-12-10T10:00:00+08:00",
            "retired": False,
            "codex": {
                "mutable_from": "2026-12-09", "scan_complete": True,
                "scan_errors": {"unreadable_files": 0, "invalid_json_lines": 0, "invalid_timestamps": 0},
                "daily": [{"date": "2026-12-10", "models": [{"model": "brand-new-used", "input": 100, "output": 0, "cache_read": 0, "cache_write": 0}]}],
            },
            "external": {},
        }), encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            code = watch.main(["--fixture-dir", str(self.fixtures), "--data-dir", str(self.data), "--repo-root", str(repo), "--as-of", "2027-01-08"])
        self.assertEqual(code, 0)
        report = json.loads(out.getvalue())
        self.assertIn("brand-new-used", {c["model"] for c in report["changes"]})

    def test_conflicting_official_rows_are_not_applied(self) -> None:
        catalog = ledger.load_catalog(self.data)
        observations = {
            "alias-a": {"provider": "openai", "raw_model": "alias-a", "rates_per_million": {"input": 1, "output": 2}, "source_url": "https://example.com", "basis": "test"},
            "alias-b": {"provider": "openai", "raw_model": "alias-b", "rates_per_million": {"input": 9, "output": 9}, "source_url": "https://example.com", "basis": "test"},
        }
        with mock.patch.object(catalog, "canonical", side_effect=lambda name: "gpt-6.2-sol"):
            plan = watch.plan_updates(catalog, observations, {"days": []}, "2027-01-08")
        self.assertEqual(plan["changes"], [])
        self.assertEqual(plan["attention"][0]["reason"], "ambiguous_official_rows")


if __name__ == "__main__":
    unittest.main()
