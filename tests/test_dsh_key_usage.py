from __future__ import annotations

import datetime as dt
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dsh = load_module("dsh_key_usage_under_test", ROOT / "scripts" / "dsh_key_usage.py")
opencode = load_module("opencode_key2_usage_dsh_test", ROOT / "scripts" / "opencode_key2_usage.py")
SHANGHAI = dt.timezone(dt.timedelta(hours=8))


def stamp(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(dt.datetime(year, month, day, hour, minute, tzinfo=SHANGHAI).timestamp() * 1000)


def event(t: int, slot: int, *, model: str = "DeepSeek-V4.1-Flash-1214", **tokens) -> dict:
    usage = {
        "input": tokens.get("input", 0),
        "output": tokens.get("output", 0),
        "cache_read": tokens.get("cache_read", 0),
        "cache_write": tokens.get("cache_write", 0),
        "reasoning": tokens.get("reasoning", 0),
    }
    return {
        "v": 1,
        "id": f"event-{t}-{slot}",
        "t": t,
        "profile": "web",
        "slot": slot,
        "key_id": f"sha256:slot{slot}",
        "model": model,
        "purpose": "primary",
        "tokens": usage,
        "ok": True,
    }


class DshKeyUsageTests(unittest.TestCase):
    def collect(self, root: Path):
        return dsh.collect_dsh_daily(
            home=root,
            timezone="Asia/Shanghai",
            since="2026-12-15",
            until="2026-12-18",
            ledger_dir=root / ".dsh" / "oneapi-split",
        )

    def write_events(self, root: Path, *items: dict | str) -> None:
        directory = root / ".dsh" / "oneapi-split"
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "usage-2026-12.jsonl").open("a", encoding="utf-8") as handle:
            for item in items:
                handle.write(item if isinstance(item, str) else json.dumps(item))
                handle.write("\n")

    def test_missing_ledger_is_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(self.collect(Path(tmp)))

    def test_external_slots_are_summed_and_primary_is_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write_events(
                root,
                event(stamp(2026, 12, 17, 9), 1, input=9000, output=900, cache_read=90000),
                event(stamp(2026, 12, 17, 10), 2, input=100, output=20, cache_read=1000, reasoning=5),
                event(stamp(2026, 12, 17, 11), 3, input=30, output=10, cache_read=500, cache_write=7),
                event(stamp(2026, 12, 17, 12), 2, model="Other-Model", input=1, output=2, cache_read=3),
            )
            result = self.collect(root)

        self.assertEqual(result["stats"]["events"], 4)
        self.assertEqual(result["stats"]["primary_calls"], 1)
        self.assertEqual(result["stats"]["external_calls"], 3)
        self.assertEqual([point["date"] for point in result["daily"]], ["2026-12-17"])
        store = {
            entry["model"]: entry
            for entry in result["daily"][0]["models"]
        }
        ds = store["DeepSeek-V4.1-Flash-1214"]
        self.assertEqual(
            (ds["requests"], ds["input"], ds["output"], ds["cache_read"], ds["cache_write"], ds["tokens"]),
            (2, 130, 30, 1500, 7, 1667),
        )
        self.assertNotIn("reasoning", ds)  # reasoning is informational, not added twice
        self.assertEqual(store["Other-Model"]["tokens"], 6)

    def test_events_are_grouped_by_shanghai_day_and_invalid_rows_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.write_events(
                root,
                event(stamp(2026, 12, 17, 23, 59), 2, input=10, output=1, cache_read=100),
                event(stamp(2026, 12, 18, 0, 1), 3, input=20, output=2, cache_read=200),
                "{broken json",
                {**event(stamp(2026, 12, 17, 12), 2, input=1, output=1), "v": 2},
                {**event(stamp(2026, 12, 17, 12), 2, input=0, output=0), "tokens": {"input": 0}},
            )
            result = self.collect(root)

        self.assertEqual(result["stats"]["malformed"], 1)
        self.assertEqual(result["stats"]["ignored"], 2)
        self.assertEqual([point["date"] for point in result["daily"]], ["2026-12-17", "2026-12-18"])
        self.assertEqual([point["tokens"] for point in result["daily"]], [111, 222])

    def test_merges_fresh_opencode_and_dsh_without_dropping_either(self):
        opencode_section = {
            "daily": [{
                "date": "2026-12-17",
                "requests": 1,
                "tokens": 70,
                "models": [{
                    "model": "DeepSeek-V4.1-Flash-1214",
                    "requests": 1,
                    "input": 10, "output": 10, "cache_read": 50, "cache_write": 0, "tokens": 70,
                }],
            }],
            "stats": {"calls": 3, "key3_calls": 1},
        }
        dsh_section = {
            "daily": [{
                "date": "2026-12-17",
                "requests": 2,
                "tokens": 100,
                "models": [{
                    "model": "DeepSeek-V4.1-Flash-1214",
                    "requests": 2,
                    "input": 20, "output": 10, "cache_read": 70, "cache_write": 0, "tokens": 100,
                }],
            }],
            "stats": {"events": 4, "external_calls": 2},
        }
        combined = dsh.merge_fresh_sections(opencode_section, dsh_section)
        self.assertEqual(combined["daily"][0]["requests"], 3)
        self.assertEqual(combined["daily"][0]["tokens"], 170)
        entry = combined["daily"][0]["models"][0]
        self.assertEqual((entry["input"], entry["output"], entry["cache_read"], entry["tokens"]), (30, 20, 120, 170))
        self.assertEqual(combined["stats"]["calls"], 3)
        self.assertEqual(combined["stats"]["dsh"]["external_calls"], 2)
        self.assertIs(dsh.merge_fresh_sections(None, None), None)
        self.assertEqual(dsh.merge_fresh_sections(None, dsh_section)["daily"], dsh_section["daily"])

        durable = opencode.merge_section(None, combined, since="2026-11-09", collected_at="2026-12-18T17:00:00+08:00")
        stored = opencode.section_daily(durable)[0]["models"][0]
        self.assertEqual(sum(stored[field] for field in dsh.TOKEN_FIELDS), 170)


if __name__ == "__main__":
    unittest.main()
