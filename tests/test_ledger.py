import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ledger_pipeline", ROOT / "scripts" / "usage_pipeline.py")
pipeline = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pipeline)


class LedgerTests(unittest.TestCase):
    def test_published_ledger_preserves_accounts_when_offline(self):
        original = json.loads((ROOT / "public/usage.json").read_text())
        self.assertFalse({"daily", "source_status", "oneapi", "tools"} & original.keys())
        with tempfile.TemporaryDirectory() as tmp:
            empty_status = Path(tmp) / "missing.json"
            path = Path(tmp) / "usage.json"
            path.write_text(json.dumps(original))
            with (
                patch.dict(pipeline.os.environ, {"ONEAPI_STATUS_PATH": str(empty_status)}),
                patch.object(pipeline, "local_today", return_value=original["days"][-1]["date"]),
                patch.object(pipeline, "fetch_cursor_usage", return_value={"available": False}),
            ):
                refreshed = pipeline.collect_usage(
                    Path(tmp), original["timezone"], 500,
                    machine_id="mac-m4-local", machines_dir=ROOT / "public/machines",
                    merge_only=True, usage_json_path=path, skip_oneapi_live=True,
                )
        self.assertEqual(refreshed["sources"]["oneapi"]["status"], "stale")
        self.assertEqual(refreshed["gatewayStart"], original["gatewayStart"])
        self.assertEqual(refreshed["gatewayEnd"], original["gatewayEnd"])
        self.assertEqual(len(original["days"]), len(refreshed["days"]))
        for old, new in zip(original["days"], refreshed["days"]):
            with self.subTest(date=old["date"]):
                for key in ("date", "cache", "byFamilyCache", "gateway", "external"):
                    self.assertEqual(old[key], new[key])
                before = {(m["family"], m["name"]): m for m in old["models"]}
                after = {(m["family"], m["name"]): m for m in new["models"]}
                self.assertEqual(before.keys(), after.keys())
                for key, model in before.items():
                    for field in ("tokens", "gateway", "external", "cache", "gatewayCache"):
                        self.assertEqual(model.get(field), after[key].get(field), (key, field))
                    self.assertAlmostEqual(model["cost"], after[key]["cost"], places=7)

    def test_request_without_usage_does_not_block_other_models(self):
        api = pipeline.oneapi_usage
        gateway = api.aggregate_rows([
            {"date": "2026-06-05", "model_name": "empty", "requests": 1},
            {"date": "2026-06-05", "model_name": "acme-7", "requests": 1,
             "input": 100, "quota": 250000},
        ])
        rows = pipeline.reconcile_oneapi_rows([], gateway)
        result = pipeline.ledger_payload(rows, gateway, {}, timezone="Asia/Shanghai")
        self.assertEqual(result["days"][0]["gateway"], 1.0)
        self.assertEqual([m["name"] for m in result["days"][0]["models"]], ["acme-7"])

    def test_offline_uses_same_template_without_loader_or_unescaped_script_data(self):
        site = pipeline.ledger_site
        source = site.render_html()
        self.assertIn("fetch('./usage.json'", source)
        label = "</script><script>alert(1)</script>"
        offline = site.render_html({"days": [{"name": label}]})
        self.assertNotIn("fetch(", offline)
        self.assertNotIn("usage.json", offline)
        self.assertNotIn(label, offline)
        self.assertIn("Usage &amp; cost", offline)

    def test_rolling_window_preserves_separate_charges_for_the_same_gpt_id(self):
        api = pipeline.oneapi_usage
        data = api.aggregate_rows([
            {"date": "2026-10-01", "model_name": "gpt-5.5", "input": 10, "cache_read": 5,
             "output": 2, "requests": 1, "quota": 250000},
            {"date": "2026-10-01", "model_name": "gpt-5.5", "input": 4, "cache_read": 6,
             "output": 1, "requests": 1, "quota": 50000, "estimated": True},
        ], window_start="2026-10-01", window_end="2026-10-01")
        local = pipeline.empty_daily_row("2026-10-01")
        local.update(codex_tokens=80, codex_input=20, codex_cache_read=60,
                     codex_models=[{"model": "gpt-5.5", "tokens": 80, "input": 20, "cache_read": 60}])
        for _ in range(2):
            row = pipeline.reconcile_codex_rows([local], data["codex"])[0]
            public = pipeline.ledger_day(row, pipeline.gateway_model_index(data))
            model, = public["models"]
            self.assertEqual((model["tokens"], model["gatewayTokens"]), (108, 28))
            self.assertEqual((model["cache"], model["gatewayCache"]), (71, 11))
            self.assertEqual((model["gateway"], model["external"]), (1.0, 0.2))
            data = api.retained_gateway({
                "days": [public], "gatewayStart": "2026-10-01", "gatewayEnd": "2026-10-01",
                "timezone": "Asia/Shanghai",
            })
