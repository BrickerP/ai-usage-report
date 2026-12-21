from __future__ import annotations

import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from ledger import pricing as ledger
from ledger.common import DATA_DIR as REPO_DATA_DIR
from ledger.reducer import reduce_ledger
import prices


class LedgerFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data = Path(self._tmp.name) / "pricing"
        shutil.copytree(ledger.DEFAULT_DATA_DIR, self.data)


class MigrationAndResolverTests(unittest.TestCase):
    def test_migrated_rates_aliases_and_unresolved_load_with_known_values(self) -> None:
        catalog = ledger.load_catalog()
        self.assertTrue(catalog.version.startswith("ledger-"))
        self.assertEqual(len([e for e in catalog.events if e["model"] == "gpt-6.3-astra"]), 1)
        entry = catalog.resolve_entry("gpt-6.3-astra", "2026-12-15")
        self.assertEqual(entry["canonical_model"], "gpt-6.3-astra")
        self.assertAlmostEqual(entry["input"], 8e-6)
        self.assertAlmostEqual(entry["output"], 4e-5)
        self.assertAlmostEqual(entry["cache_read"], 4e-7)
        self.assertAlmostEqual(entry["cache_create"], 1e-5)
        self.assertEqual(catalog.canonical("gpt-reserve"), "gpt-5.6-luna")
        self.assertEqual(catalog.canonical("gpt-6.1-sol-满血版"), "gpt-6.1-sol")
        self.assertEqual(catalog.canonical("codex-auto-review"), "gpt-5.5")
        self.assertEqual(catalog.unresolved_models, ["gpt-5.3-codex-spark"])
        self.assertIsNone(catalog.resolve("gpt-5.3-codex-spark", "2026-12-15"))

    def test_repo_data_reduction_audit_has_no_unregistered_gap(self) -> None:
        _public_ledger, audit = reduce_ledger(REPO_DATA_DIR)
        self.assertFalse(audit["summary"]["attentionRequired"], audit["alerts"])
        self.assertEqual(audit["summary"]["alertModels"], [])
        self.assertEqual(audit["summary"]["unpricedModels"], ["gpt-5.3-codex-spark"])
        self.assertEqual(audit["summary"]["knownUnresolvedTokens"], audit["summary"]["unpricedTokens"])
        self.assertEqual(audit["summary"]["pricedTokens"] + audit["summary"]["unpricedTokens"], audit["summary"]["tokens"])


class AppendOnlyTests(LedgerFixture):
    def test_append_new_rate_changes_only_one_line_and_is_effective_by_date(self) -> None:
        before = (self.data / "rates.jsonl").read_bytes()
        result = ledger.append_rate(
            self.data, "gpt-6.2-sol", {"input": 3, "output": 12, "cache_read": 0.3, "cache_create": 3},
            effective_from="2027-01-08", recorded_at="2027-01-08T01:00:00+08:00",
            source_url="https://developers.openai.com/api/docs/pricing",
        )
        self.assertEqual(result["status"], "appended")
        after = (self.data / "rates.jsonl").read_bytes()
        self.assertTrue(after.startswith(before))
        self.assertEqual(after[len(before):].count(b"\n"), 1)
        catalog = ledger.load_catalog(self.data)
        old = catalog.resolve_entry("gpt-6.2-sol", "2027-01-07")
        new = catalog.resolve_entry("gpt-6.2-sol", "2027-01-08")
        self.assertAlmostEqual(old["input"], 2e-6)
        self.assertAlmostEqual(new["input"], 3e-6)
        self.assertEqual(result["event"]["recorded_at"], "2027-01-07T17:00:00Z")
        retry = ledger.append_rate(
            self.data, "gpt-6.2-sol", {"input": 3, "output": 12, "cache_read": 0.3, "cache_create": 3},
            effective_from="2027-02-01", recorded_at="2027-02-01T00:00:00Z",
            source_url="https://developers.openai.com/api/docs/pricing",
        )
        self.assertEqual(retry["status"], "unchanged")
        self.assertEqual((self.data / "rates.jsonl").read_bytes(), after)

    def test_history_rewrite_requires_explicit_correction_and_keeps_old_line(self) -> None:
        with self.assertRaisesRegex(ledger.PricingLedgerError, "correction=true"):
            ledger.append_rate(
                self.data, "gpt-6.2-sol", {"input": 2.5, "output": 10, "cache_read": 0.1, "cache_create": 2.5},
                effective_from="2026-01-01", recorded_at="2027-01-09T00:00:00Z",
                source_url="https://example.com/pricing",
            )
        before = (self.data / "rates.jsonl").read_bytes()
        with self.assertRaisesRegex(ledger.PricingLedgerError, "requires a non-empty reason"):
            ledger.append_rate(
                self.data, "gpt-6.2-sol", {"input": 2.5, "output": 10, "cache_read": 0.1, "cache_create": 2.5},
                effective_from="2026-01-01", recorded_at="2027-01-09T00:00:00Z",
                source_url="https://example.com/pricing", correction=True,
            )
        fixed = ledger.append_rate(
            self.data, "gpt-6.2-sol", {"input": 2.5, "output": 10, "cache_read": 0.1, "cache_create": 2.5},
            effective_from="2026-01-01", recorded_at="2027-01-09T00:00:00Z",
            source_url="https://example.com/pricing", correction=True, reason="official price sheet corrected",
        )
        self.assertEqual(fixed["status"], "appended")
        self.assertTrue((self.data / "rates.jsonl").read_bytes().startswith(before))
        catalog = ledger.load_catalog(self.data)
        self.assertAlmostEqual(catalog.resolve_entry("gpt-6.2-sol", "2026-12-05")["input"], 2.5e-6)
        self.assertTrue(catalog.resolve_entry("gpt-6.2-sol", "2026-12-05")["rule_id"])

    def test_bad_dates_and_decreasing_record_time_are_rejected(self) -> None:
        base = {"input": 1, "output": 2}
        with self.assertRaises(ledger.PricingLedgerError):
            ledger.append_rate(self.data, "new-model", base, effective_from="2026-13-01", recorded_at="2027-01-01T00:00:00Z", source_url="https://example.com/p")
        with self.assertRaises(ledger.PricingLedgerError):
            ledger.append_rate(self.data, "gpt-6.2-sol", {**base, "input": 9}, effective_from="2027-02-01", recorded_at="2026-12-01T00:00:00Z", source_url="https://example.com/p")
        with self.assertRaises(ledger.PricingLedgerError):
            ledger.append_rate(self.data, "new-model", {"input": -1, "output": 2}, effective_from="2027-02-01", recorded_at="2027-02-01T00:00:00Z", source_url="https://example.com/p")

    def test_corrupt_jsonl_fails_closed(self) -> None:
        with (self.data / "rates.jsonl").open("a", encoding="utf-8") as handle:
            handle.write("{not json\n")
        with self.assertRaisesRegex(ledger.PricingLedgerError, "invalid JSON"):
            ledger.load_catalog(self.data)


class AliasAndUnresolvedTests(LedgerFixture):
    def test_alias_append_is_idempotent_and_immutable(self) -> None:
        result = ledger.append_alias(self.data, "GPT Alias", "gpt-6.3-astra", verified_at="2027-01-01", reason="gateway response names canonical model")
        self.assertEqual(result["status"], "appended")
        again = ledger.append_alias(self.data, "GPT Alias", "gpt-6.3-astra", verified_at="2027-01-02", reason="ignored on identical retry")
        self.assertEqual(again["status"], "unchanged")
        with self.assertRaisesRegex(ledger.PricingLedgerError, "already maps"):
            ledger.append_alias(self.data, "GPT Alias", "gpt-6.2-sol", reason="conflict")
        with self.assertRaisesRegex(ledger.PricingLedgerError, "chains"):
            ledger.append_alias(self.data, "Second Alias", "GPT Alias", reason="chain")
        with self.assertRaisesRegex(ledger.PricingLedgerError, "direct rates"):
            ledger.append_alias(self.data, "gpt-6.2-sol", "gpt-6.3-astra", reason="mask direct")
        catalog = ledger.load_catalog(self.data)
        self.assertEqual(catalog.resolve_entry("GPT Alias", "2027-01-01")["canonical_model"], "gpt-6.3-astra")

    def test_unresolved_stays_append_only_allowlisted_until_rate_is_appended(self) -> None:
        ledger.append_unresolved(self.data, "brand-new-model", reason="official page lists research preview only", checked_at="2026-12-17", source_url="https://example.com/model")
        catalog = ledger.load_catalog(self.data)
        self.assertEqual(catalog.unresolved_models, ["brand-new-model", "gpt-5.3-codex-spark"])
        payload = {"generatedAt": "2027-01-03T00:00:00+08:00", "days": [{"date": "2027-01-03", "models": [{"family": "Codex", "name": "brand-new-model", "tokens": 100, "input": 100, "output": 0, "cacheRead": 0, "cacheWrite": 0}]}]}
        fresh = ledger.audit_usage(catalog, payload, as_of="2030-12-20")
        self.assertFalse(fresh["summary"]["attentionRequired"])
        self.assertEqual(fresh["gaps"][0]["reason"], "known_unresolved")
        with self.assertRaisesRegex(ledger.PricingLedgerError, "has direct rates"):
            ledger.append_unresolved(self.data, "gpt-6.3-astra", reason="bad", checked_at="2027-01-02", source_url="https://example.com/model")
        ledger.append_rate(self.data, "brand-new-model", {"input": 1, "output": 2}, effective_from="2027-01-03", recorded_at="2027-01-03T00:00:00Z", source_url="https://example.com/pricing")
        resolved = ledger.audit_usage(ledger.load_catalog(self.data), payload, as_of="2027-01-03")
        self.assertEqual(resolved["summary"]["unpricedTokens"], 0)


class AuditAndCliTests(LedgerFixture):
    def test_partial_coverage_splits_sources_and_never_trusts_legacy_bool(self) -> None:
        payload = {"generatedAt": "2026-12-17T00:00:00+08:00", "days": [{"date": "2026-12-16", "models": [
            {"family": "Codex", "name": "mystery-model", "tokens": 1000, "cost": 123.0, "unpriced": False, "gatewayTokens": 900, "gateway": 1.0, "external": None, "input": 500, "output": 100, "cacheRead": 300, "cacheWrite": 100},
            {"family": "Codex", "name": "gpt-6.3-astra", "tokens": 1000, "cost": 0.5, "unpriced": False, "gatewayTokens": 300, "gateway": 1.0, "external": 0.2, "externalTokens": 100, "input": 500, "output": 100, "cacheRead": 300, "cacheWrite": 100},
            {"family": "Claude", "name": "Legacy unknown", "tokens": 500, "cost": 174.0, "unpriced": False, "input": None, "output": None, "cacheRead": None, "cacheWrite": None},
            {"family": "Codex", "name": "gpt-5.3-codex-spark", "tokens": 200, "cost": 0.0, "unpriced": False, "input": 100, "output": 50, "cacheRead": 25, "cacheWrite": 25},
            {"family": "Gemini", "name": "gemini-4-neon", "tokens": 1000, "cost": 3.0, "unpriced": False, "input": 1000, "output": 0, "cacheRead": 0, "cacheWrite": 0},
            {"family": "Gemini", "name": "gemini-mystery-local", "tokens": 50, "cost": 0.0, "unpriced": True, "input": 50, "output": 0, "cacheRead": 0, "cacheWrite": 0},
        ]}]}
        audit = ledger.audit_usage(ledger.load_catalog(), payload, as_of="2026-12-17")
        summary = audit["summary"]
        self.assertEqual(summary["tokens"], 3750)
        self.assertEqual(summary["unpricedTokens"], 350)
        self.assertEqual(summary["pricedTokens"], 3400)
        self.assertEqual(summary["attentionTokens"], 150)
        self.assertEqual(summary["knownUnresolvedTokens"], 200)
        self.assertEqual(
            [(g["model"], g["unpricedTokens"], g["reason"], g["allowlisted"]) for g in audit["alerts"]],
            [
                ("mystery-model", 100, "missing_rate", False),
                ("gemini-mystery-local", 50, "missing_rate", False),
            ],
        )
        self.assertTrue(summary["attentionRequired"])

    def test_missing_rate_component_and_external_estimate_are_separate_gaps(self) -> None:
        ledger.append_rate(self.data, "partial-rate-model", {"input": 1, "output": 2}, effective_from="2026-12-01", recorded_at="2027-01-01T00:00:00Z", source_url="https://example.com/pricing")
        payload = {"generatedAt": "2026-12-17T00:00:00+08:00", "days": [{"date": "2026-12-16", "models": [
            {"family": "Codex", "name": "partial-rate-model", "tokens": 100, "cost": 0.0, "input": 50, "output": 10, "cacheRead": 40, "cacheWrite": 0},
            {"family": "DeepSeek", "name": "external-unpriced", "tokens": 80, "cost": 0.0, "requests": 3, "externalTokens": 80, "gateway": None, "external": None},
        ]}]}
        audit = ledger.audit_usage(ledger.load_catalog(self.data), payload, as_of="2026-12-17")
        reasons = {(g["model"], g["reason"], g["unpricedTokens"]) for g in audit["alerts"]}
        self.assertIn(("partial-rate-model", "missing_rate_component", 100), reasons)
        self.assertIn(("external-unpriced", "missing_external_rate", 80), reasons)

    def test_baseline_reports_new_worsened_resolved_and_deduplicates(self) -> None:
        catalog = ledger.load_catalog(self.data)
        def payload(tokens: int, other: int = 0):
            return {"generatedAt": "2026-12-17T00:00:00+08:00", "days": [{"date": "2026-12-16", "models": [{"family": "Codex", "name": "mystery", "tokens": tokens, "input": tokens, "output": 0, "cacheRead": 0, "cacheWrite": 0}] + ([{"family": "Codex", "name": "other-mystery", "tokens": other, "input": other, "output": 0, "cacheRead": 0, "cacheWrite": 0}] if other else [])}]}
        first = ledger.audit_usage(catalog, payload(100), as_of="2026-12-17")
        self.assertTrue(ledger.compare_with_baseline(first, {"schema": ledger.BASELINE_SCHEMA, "alerts": []})["notify"])
        baseline = ledger.build_baseline(first)
        same = ledger.compare_with_baseline(first, baseline)
        self.assertFalse(same["notify"])
        self.assertEqual(len(same["unchanged"]), 1)
        worse = ledger.audit_usage(catalog, payload(150, 25), as_of="2026-12-17")
        comparison = ledger.compare_with_baseline(worse, baseline)
        self.assertTrue(comparison["notify"])
        self.assertEqual(len(comparison["worsened"]), 1)
        self.assertEqual(comparison["worsened"][0]["previousUnpricedTokens"], 100)
        self.assertEqual(len(comparison["new"]), 1)
        resolved = ledger.audit_usage(catalog, {"generatedAt": "2026-12-17T00:00:00+08:00", "days": []}, as_of="2026-12-17")
        done = ledger.compare_with_baseline(resolved, baseline)
        self.assertFalse(done["notify"])
        self.assertEqual(len(done["resolved"]), 1)

    def test_reducer_prices_same_model_by_usage_date(self) -> None:
        ledger.append_rate(self.data, "gpt-6.2-sol", {"input": 3, "output": 12, "cache_read": 0.3, "cache_create": 3}, effective_from="2027-01-08", recorded_at="2027-01-08T00:00:00Z", source_url="https://example.com/pricing")
        src = Path(self._tmp.name) / "src_data"
        (src / "machines").mkdir(parents=True)
        (src / "machines" / "m1.json").write_text(json.dumps({
            "schema_version": 5, "machine_id": "m1", "hostname": "m1.local",
            "timezone": "Asia/Shanghai", "collected_at": "2027-01-08T12:00:00+08:00",
            "retired": False,
            "codex": {
                "mutable_from": "2027-01-07", "scan_complete": True,
                "scan_errors": {"unreadable_files": 0, "invalid_json_lines": 0, "invalid_timestamps": 0},
                "daily": [
                    {"date": "2027-01-07", "models": [{"model": "gpt-6.2-sol", "input": 1_000_000, "output": 1_000_000, "cache_read": 1_000_000, "cache_write": 1_000_000}]},
                    {"date": "2027-01-08", "models": [{"model": "gpt-6.2-sol", "input": 1_000_000, "output": 1_000_000, "cache_read": 1_000_000, "cache_write": 1_000_000}]},
                ],
            },
            "external": {},
        }), encoding="utf-8")
        public_ledger, audit = reduce_ledger(src, self.data)
        self.assertFalse(audit["summary"]["attentionRequired"])
        by_day = {d["date"]: d["models"][0]["cost"] for d in public_ledger["days"]}
        # Old rate: $2 + $10 + $0.1 + $2.5 = 14.6. New rate: $3 + $12 + $0.3 + $3 = 18.3.
        self.assertAlmostEqual(by_day["2027-01-07"], 14.6)
        self.assertAlmostEqual(by_day["2027-01-08"], 18.3)

    def test_cli_check_usage_supports_both_json_and_data_dir(self) -> None:
        payload = {"generatedAt": "2026-12-17T00:00:00+08:00", "days": [{"date": "2026-12-16", "models": [{"family": "Codex", "name": "brand-new", "tokens": 10, "input": 10, "output": 0, "cacheRead": 0, "cacheWrite": 0}]}]}
        usage_path = Path(self._tmp.name) / "usage.json"
        usage_path.write_text(json.dumps(payload), encoding="utf-8")
        baseline = Path(self._tmp.name) / "alerts.json"
        out = io.StringIO()
        with redirect_stdout(out):
            code = prices.main(["--data-dir", str(self.data), "check-usage", str(usage_path), "--as-of", "2026-12-17", "--baseline", str(baseline), "--write-baseline", str(baseline)])
        self.assertEqual(code, 0)
        report = json.loads(out.getvalue())
        self.assertTrue(report["summary"]["attentionRequired"])
        self.assertTrue(report["comparison"]["notify"])
        self.assertTrue(baseline.exists())
        out = io.StringIO()
        with redirect_stdout(out):
            code = prices.main(["--data-dir", str(self.data), "check-usage", str(usage_path), "--as-of", "2026-12-17", "--fail-on-alert"])
        self.assertEqual(code, 2)
        out = io.StringIO()
        with redirect_stdout(out):
            code = prices.main(["--data-dir", str(self.data), "append", "brand-new", "--effective-from", "2026-12-16", "--rate", "input=1", "--rate", "output=2", "--source-url", "https://example.com/pricing", "--recorded-at", "2027-01-01T00:00:00Z"])
        self.assertEqual(code, 0)
        out = io.StringIO()
        with redirect_stdout(out):
            code = prices.main(["--data-dir", str(self.data), "check-usage", str(usage_path), "--as-of", "2026-12-17", "--fail-on-alert"])
        self.assertEqual(code, 0)
        # Directory mode against the real repo data/
        out = io.StringIO()
        with redirect_stdout(out):
            code = prices.main(["--data-dir", str(self.data), "check-usage", str(REPO_DATA_DIR), "--fail-on-alert"])
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
