from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import collect
from ledger.common import DATA_DIR as REPO_DATA_DIR
from ledger.common import PRICING_DATA_DIR
from ledger.reducer import reduce_ledger
from ledger.site import build_site, render_html
from ledger.sources import antigravity as antigravity_src
from ledger.sources import codex as codex_src
from ledger.sources import cursor as cursor_src
from ledger.sources import oneapi as oneapi_src
from ledger.store import (
    load_machine_ledgers,
    update_cursor_ledger,
    update_machine_ledger,
    update_oneapi_ledger,
)


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


class StoreInvariantTests(unittest.TestCase):
    def test_mutable_from_advances_on_clean_scan_and_caps_lookback_on_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            home = root / "home"
            home.mkdir()
            # Seed an older machine ledger stuck at 2026-09-08 with scan_complete=False
            _write_json(data_dir / "machines" / "m1.json", {
                "schema_version": 5, "machine_id": "m1", "hostname": "m1.local",
                "timezone": "Asia/Shanghai", "collected_at": "2026-12-20T10:00:00+08:00",
                "retired": False,
                "codex": {
                    "mutable_from": "2026-09-08", "scan_complete": False,
                    "scan_errors": {"unreadable_files": 0, "invalid_json_lines": 1, "invalid_timestamps": 0},
                    "daily": [
                        {"date": "2026-12-20", "models": [{"model": "gpt-6.2-sol", "input": 500, "output": 50, "cache_read": 1000, "cache_write": 0}]},
                    ],
                },
                "external": {},
            })
            # 1) Incomplete scan caps mutable_from to 14 days back (2026-12-07), never stuck in September!
            fake_incomplete = {
                "daily": [{"date": "2026-12-20", "models": [{"model": "gpt-6.2-sol", "input": 100, "output": 10, "cache_read": 200, "cache_write": 0}]}],
                "scan_complete": False,
                "scan_errors": {"unreadable_files": 0, "invalid_json_lines": 1, "invalid_timestamps": 0},
            }
            with mock.patch.object(codex_src, "collect_codex_daily", return_value=fake_incomplete) as mock_scan:
                update_machine_ledger(
                    data_dir, machine_id="m1", hostname="m1.local", home=home,
                    today="2026-12-21", now_iso="2026-12-21T08:00:00+08:00", skip_external=True,
                )
            self.assertEqual(mock_scan.call_args.kwargs["since"], "2026-12-07")
            stored = json.loads((data_dir / "machines" / "m1.json").read_text(encoding="utf-8"))
            self.assertEqual(stored["codex"]["mutable_from"], "2026-12-07")
            # High-water protected the higher 2026-12-20 value!
            self.assertEqual(stored["codex"]["daily"][0]["models"][0]["input"], 500)

            # 2) Clean scan advances mutable_from to yesterday (2026-12-20) even though high-water kept prior 2026-12-20!
            fake_clean = {
                "daily": [{"date": "2026-12-20", "models": [{"model": "gpt-6.2-sol", "input": 100, "output": 10, "cache_read": 200, "cache_write": 0}]}],
                "scan_complete": True,
                "scan_errors": {"unreadable_files": 0, "invalid_json_lines": 0, "invalid_timestamps": 0},
            }
            with mock.patch.object(codex_src, "collect_codex_daily", return_value=fake_clean):
                res = update_machine_ledger(
                    data_dir, machine_id="m1", hostname="m1.local", home=home,
                    today="2026-12-21", now_iso="2026-12-21T09:00:00+08:00", skip_external=True,
                )
            self.assertTrue(res["changed"])
            stored2 = json.loads((data_dir / "machines" / "m1.json").read_text(encoding="utf-8"))
            self.assertEqual(stored2["codex"]["mutable_from"], "2026-12-20")
            self.assertEqual(stored2["codex"]["daily"][0]["models"][0]["input"], 500)

            # 3) Same-day idle repeat skips rewriting the file (eliminates idle M3 heartbeat commits)
            with mock.patch.object(codex_src, "collect_codex_daily", return_value=fake_clean):
                res_idle = update_machine_ledger(
                    data_dir, machine_id="m1", hostname="m1.local", home=home,
                    today="2026-12-21", now_iso="2026-12-21T16:00:00+08:00", skip_external=True,
                )
            self.assertFalse(res_idle["changed"])
            stored3 = json.loads((data_dir / "machines" / "m1.json").read_text(encoding="utf-8"))
            self.assertEqual(stored3["collected_at"], "2026-12-21T09:00:00+08:00")

    def test_retired_machine_and_duplicate_active_hostname_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            _write_json(data_dir / "machines" / "old.json", {
                "schema_version": 5, "machine_id": "old", "hostname": "same.local",
                "timezone": "Asia/Shanghai", "collected_at": "2026-08-01T00:00:00+08:00",
                "retired": True, "codex": {"mutable_from": "2026-07-31", "scan_complete": True, "scan_errors": {}, "daily": []}, "external": {},
            })
            with self.assertRaisesRegex(ValueError, "retired"):
                update_machine_ledger(data_dir, machine_id="old", hostname="same.local", home=Path(tmp), skip_codex=True, skip_external=True)

            # Active + retired sharing a hostname is allowed; two active machines sharing a hostname is rejected.
            _write_json(data_dir / "machines" / "a.json", {
                "schema_version": 5, "machine_id": "a", "hostname": "same.local",
                "timezone": "Asia/Shanghai", "collected_at": "2026-12-20T00:00:00+08:00",
                "retired": False, "codex": {"mutable_from": "2026-12-19", "scan_complete": True, "scan_errors": {}, "daily": []}, "external": {},
            })
            self.assertEqual(len(load_machine_ledgers(data_dir)), 2)
            _write_json(data_dir / "machines" / "b.json", {
                "schema_version": 5, "machine_id": "b", "hostname": "same.local",
                "timezone": "Asia/Shanghai", "collected_at": "2026-12-20T00:00:00+08:00",
                "retired": False, "codex": {"mutable_from": "2026-12-19", "scan_complete": True, "scan_errors": {}, "daily": []}, "external": {},
            })
            with self.assertRaisesRegex(ValueError, "duplicate active hostname"):
                load_machine_ledgers(data_dir)

    def test_oneapi_and_cursor_preserve_history_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            with mock.patch.object(oneapi_src, "collect_oneapi_rows", return_value={
                "window_start": "2026-12-01", "window_end": "2026-12-20",
                "timezone": "Asia/Shanghai", "captured_at": "2026-12-20T12:00:00+08:00",
                "silent_sso_attempted": False,
                "rows": [{"date": "2026-12-10", "model": "deepseek-v4.1-flash-1214", "source": "", "requests": 3, "input": 100, "output": 20, "cache_read": 50, "cache_write": 0, "quota": 250_000}],
            }):
                update_oneapi_ledger(data_dir, today="2026-12-20", now_iso="2026-12-20T12:00:00+08:00")
            with mock.patch.object(oneapi_src, "collect_oneapi_rows", side_effect=oneapi_src.OneApiReauthRequired("expired")):
                res = update_oneapi_ledger(data_dir, today="2026-12-21", now_iso="2026-12-21T12:00:00+08:00")
            self.assertEqual(res["status"], "stale")
            stored_oa = json.loads((data_dir / "accounts" / "oneapi.json").read_text(encoding="utf-8"))
            self.assertEqual(len(stored_oa["daily"]), 1)
            self.assertEqual(stored_oa["status"]["error"], "oneapi_reauth_required")

            with mock.patch.object(cursor_src, "collect_cursor_daily", return_value={
                "available": True, "complete": True, "window_end": "2026-12-20", "last_event_day": "2026-12-10",
                "pricing_version": cursor_src.CURSOR_PRICING_VERSION, "error_code": "", "error": "",
                "daily": [{"date": "2026-12-10", "input": 10, "output": 5, "cache_read": 0, "cache_write": 0, "tokens": 15, "cost": 0.25, "models": [{"model": "claude-4", "input": 10, "output": 5, "cache_read": 0, "cache_write": 0, "tokens": 15, "cost": 0.25}]}],
            }):
                update_cursor_ledger(data_dir, home=Path(tmp), today="2026-12-20", now_iso="2026-12-20T12:00:00+08:00")
            with mock.patch.object(cursor_src, "collect_cursor_daily", return_value={
                "available": False, "complete": False, "daily": [], "window_end": "", "last_event_day": "",
                "error_code": "cursor_unavailable", "error": "keychain denied",
            }):
                res_cur = update_cursor_ledger(data_dir, home=Path(tmp), today="2026-12-21", now_iso="2026-12-21T12:00:00+08:00")
            self.assertEqual(res_cur["status"], "stale")
            stored_cur = json.loads((data_dir / "accounts" / "cursor.json").read_text(encoding="utf-8"))
            self.assertEqual(len(stored_cur["daily"]), 1)

    def test_antigravity_high_water_and_unified_gemini_list_pricing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            home = root / "home"
            home.mkdir()

            fake_ag = {
                "daily": [{
                    "date": "2026-12-21",
                    "models": [
                        {"model": "gemini-4-neon", "input": 1_000_000, "output": 100_000, "cache_read": 10_000_000, "cache_write": 0},
                        {"model": "claude-opus-5-5", "input": 1_000_000, "output": 0, "cache_read": 0, "cache_write": 0},
                    ],
                }],
                "scan_complete": True,
                "scan_errors": {"unreadable_files": 0, "invalid_json_lines": 0, "invalid_timestamps": 0},
            }
            with mock.patch.object(antigravity_src, "collect_antigravity_daily", return_value=fake_ag):
                res = update_machine_ledger(
                    data_dir, machine_id="m1", hostname="m1.local", home=home,
                    today="2026-12-21", now_iso="2026-12-21T12:00:00+08:00",
                    skip_codex=True, skip_external=True,
                )
            self.assertTrue(res["changed"])

            # Shrunk local scan must not lower stored Antigravity high-water totals.
            shrunk_ag = {
                "daily": [{"date": "2026-12-21", "models": [{"model": "gemini-4-neon", "input": 500, "output": 0, "cache_read": 0, "cache_write": 0}]}],
                "scan_complete": True,
                "scan_errors": {"unreadable_files": 0, "invalid_json_lines": 0, "invalid_timestamps": 0},
            }
            with mock.patch.object(antigravity_src, "collect_antigravity_daily", return_value=shrunk_ag):
                res2 = update_machine_ledger(
                    data_dir, machine_id="m1", hostname="m1.local", home=home,
                    today="2026-12-21", now_iso="2026-12-21T13:00:00+08:00",
                    skip_codex=True, skip_external=True,
                )
            self.assertFalse(res2["changed"])

            # Combine with One API gateway Gemini (one priced model + one legacy unpriced gateway-only model).
            _write_json(data_dir / "accounts" / "oneapi.json", {
                "schema_version": 1, "accounting_version": 2, "timezone": "Asia/Shanghai",
                "status": {"status": "fresh", "attempted_at": "2026-12-21T12:00:00+08:00", "last_success_at": "2026-12-21T12:00:00+08:00", "window_start": "2026-12-01", "window_end": "2026-12-21", "error": ""},
                "daily": [{
                    "date": "2026-12-21",
                    "rows": [
                        {"model": "gemini-4-neon", "source": "", "requests": 4, "input": 1_000_000, "output": 0, "cache_read": 0, "cache_write": 0, "quota": 250_000},
                        {"model": "gemini-4-argon", "source": "", "requests": 2, "input": 500_000, "output": 0, "cache_read": 0, "cache_write": 0, "quota": 250_000},
                    ],
                }],
            })
            public_ledger, audit = reduce_ledger(data_dir, PRICING_DATA_DIR)

        self.assertFalse(audit["summary"]["attentionRequired"], audit["alerts"])
        self.assertEqual(public_ledger["sources"]["antigravity"]["status"], "fresh")
        day_obj = public_ledger["days"][0]
        by_key = {(m["family"], m["name"]): m for m in day_obj["models"]}
        # gemini-4-neon: 2M input ($6) + 0.1M output ($1.50) + 10M cache_read ($1.50) = $9.00 list USD, gateway=1.0 CNY
        neon = by_key[("Gemini", "gemini-4-neon")]
        self.assertEqual(neon["tokens"], 12_100_000)
        self.assertAlmostEqual(neon["cost"], 9.0)
        self.assertAlmostEqual(neon["gateway"], 1.0)
        self.assertEqual(neon["requests"], 4)
        # gemini-4-argon: gateway-only legacy model falls back cleanly to gateway USD ($0.14) without alert
        argon = by_key[("Gemini", "gemini-4-argon")]
        self.assertAlmostEqual(argon["cost"], 0.14)
        self.assertFalse(argon["unpriced"])
        # Partner claude-opus-5-5 inside Antigravity routes into Claude at official Anthropic rate ($4/M input)
        opus = by_key[("Claude", "claude-opus-5-5")]
        self.assertAlmostEqual(opus["cost"], 4.0)
        self.assertNotIn("requests", opus)

    def test_unpriced_local_antigravity_gemini_raises_pricing_alert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            _write_json(data_dir / "machines" / "m1.json", {
                "schema_version": 5, "machine_id": "m1", "hostname": "m1.local",
                "timezone": "Asia/Shanghai", "collected_at": "2026-12-21T12:00:00+08:00",
                "retired": False,
                "codex": {"mutable_from": "2026-12-20", "scan_complete": True, "scan_errors": {}, "daily": []},
                "antigravity": {
                    "mutable_from": "2026-12-20", "scan_complete": False,
                    "scan_errors": {"unreadable_files": 0, "invalid_json_lines": 1, "invalid_timestamps": 0},
                    "daily": [{"date": "2026-12-21", "models": [{"model": "gemini-9-unknown", "input": 1000, "output": 100, "cache_read": 0, "cache_write": 0}]}],
                },
                "external": {},
            })
            public_ledger, audit = reduce_ledger(data_dir, PRICING_DATA_DIR)
        self.assertTrue(audit["summary"]["attentionRequired"])
        self.assertEqual(audit["summary"]["alertModels"], ["gemini-9-unknown"])
        self.assertEqual(public_ledger["sources"]["antigravity"]["status"], "stale")
        self.assertEqual(public_ledger["sources"]["antigravity"]["error"], "antigravity_scan_incomplete")


class ReducerAccuracyAndDeterminismTests(unittest.TestCase):
    def test_codex_gateway_cache_write_is_priced_at_cache_create_rate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            _write_json(data_dir / "accounts" / "oneapi.json", {
                "schema_version": 1, "accounting_version": 2, "timezone": "Asia/Shanghai",
                "status": {"status": "fresh", "attempted_at": "2026-12-07T15:00:00+08:00", "last_success_at": "2026-12-07T15:00:00+08:00", "window_start": "2026-12-07", "window_end": "2026-12-07", "error": ""},
                "daily": [{
                    "date": "2026-12-07",
                    "rows": [{
                        "model": "gpt-6.2-astra", "source": "", "requests": 10,
                        "input": 1_000_000, "output": 0, "cache_read": 1_000_000, "cache_write": 1_000_000,
                        "quota": 2_500_000,
                    }],
                }],
            })
            public_ledger, audit = reduce_ledger(data_dir, PRICING_DATA_DIR)
        self.assertFalse(audit["summary"]["attentionRequired"])
        m = public_ledger["days"][0]["models"][0]
        # gpt-6.2-astra official rates: input=$8/M, cache_read=$0.4/M, cache_create=$10/M -> $18.40 (NOT $8.80!)
        self.assertAlmostEqual(m["cost"], 18.4)
        self.assertEqual((m["cacheRead"], m["cacheWrite"]), (1_000_000, 1_000_000))

    def test_external_quota_rate_is_anchored_to_usage_date_and_does_not_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            _write_json(data_dir / "machines" / "m1.json", {
                "schema_version": 5, "machine_id": "m1", "hostname": "m1.local",
                "timezone": "Asia/Shanghai", "collected_at": "2026-12-10T12:00:00+08:00",
                "retired": False,
                "codex": {"mutable_from": "2026-12-09", "scan_complete": True, "scan_errors": {}, "daily": []},
                "external": {
                    "opencode": {
                        "collected_at": "2026-12-10T12:00:00+08:00", "recomputed_from": "2026-11-01", "stats": {},
                        "daily": [{
                            "date": "2026-12-01",
                            "models": [{"model": "DeepSeek-V4.1-Flash-1214", "requests": 1, "input": 1000, "output": 0, "cache_read": 0, "cache_write": 0}],
                        }],
                    }
                },
            })
            oneapi_payload = {
                "schema_version": 1, "accounting_version": 2, "timezone": "Asia/Shanghai",
                "status": {"status": "fresh", "attempted_at": "2026-12-10T12:00:00+08:00", "last_success_at": "2026-12-10T12:00:00+08:00", "window_start": "2026-11-15", "window_end": "2026-12-10", "error": ""},
                "daily": [{
                    "date": "2026-12-01",
                    "rows": [{"model": "deepseek-v4.1-flash-1214", "source": "", "requests": 1, "input": 1000, "output": 0, "cache_read": 0, "cache_write": 0, "quota": 250_000}],
                }],
            }
            _write_json(data_dir / "accounts" / "oneapi.json", oneapi_payload)
            first, _ = reduce_ledger(data_dir, PRICING_DATA_DIR)
            # Now append a much higher rate on 2026-12-10: 2026-12-01's external estimate must stay identical!
            oneapi_payload["daily"].append({
                "date": "2026-12-10",
                "rows": [{"model": "deepseek-v4.1-flash-1214", "source": "", "requests": 1, "input": 1000, "output": 0, "cache_read": 0, "cache_write": 0, "quota": 2_500_000}],
            })
            _write_json(data_dir / "accounts" / "oneapi.json", oneapi_payload)
            second, _ = reduce_ledger(data_dir, PRICING_DATA_DIR)
        self.assertAlmostEqual(first["days"][0]["external"], 1.0)
        self.assertAlmostEqual(second["days"][0]["external"], 1.0)

    def test_build_site_is_byte_deterministic_and_renders_offline_html(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d1 = Path(tmp) / "docs1"
            d2 = Path(tmp) / "docs2"
            build_site(data_dir=REPO_DATA_DIR, docs_dir=d1, fail_on_pricing_alert=True)
            build_site(data_dir=REPO_DATA_DIR, docs_dir=d2, fail_on_pricing_alert=True)
            for name in ("usage.json", "index.html", "ai-usage-card-light.svg", "ai-usage-card-dark.svg"):
                self.assertEqual((d1 / name).read_bytes(), (d2 / name).read_bytes(), f"{name} drifted")
            html_out = Path(tmp) / "offline.html"
            rc = collect.main(["build", "--data-dir", str(REPO_DATA_DIR), "--html-out", str(html_out)])
            self.assertEqual(rc, 0)
            html = html_out.read_text(encoding="utf-8")
            self.assertNotIn('<script id="ledger-loader">', html)
            self.assertIn('"gatewayStart":"2026-07-13"', html)
            # Verify standalone render_html produces valid script tag without unescaped '<'
            self.assertIn("<!doctype html>", render_html({"days": []}).lower())


if __name__ == "__main__":
    unittest.main()
