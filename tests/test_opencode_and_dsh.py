from __future__ import annotations

import datetime as dt
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from ledger.models import apply_gateway_alias, load_gateway_aliases
from ledger.sources import dsh as dsh_src
from ledger.sources import opencode as opencode_src
from ledger.store import update_machine_ledger

SHANGHAI = dt.timezone(dt.timedelta(hours=8))
BASE = int(dt.datetime(2026, 7, 29, 10, 0, tzinfo=SHANGHAI).timestamp() * 1000)


def stamp(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(dt.datetime(year, month, day, hour, minute, tzinfo=SHANGHAI).timestamp() * 1000)


class OpenCodeHome:
    def __init__(self, tmp: str) -> None:
        self.home = Path(tmp)
        db_path = self.home / ".local" / "share" / "opencode" / "opencode.db"
        db_path.parent.mkdir(parents=True)
        self.ledger = self.home / ".local" / "state" / "oneapi-key-split"
        self.ledger.mkdir(parents=True)
        self.db = sqlite3.connect(db_path)
        self.db.execute(
            "create table session_message (id text primary key, session_id text, type text, time_created integer, data text)"
        )
        self.count = 0

    def call(
        self,
        session: str,
        created: int,
        *,
        streamed: int = 0,
        kind: str = "assistant",
        model: str = "Opus 5.5",
        input: int = 100,
        output: int = 10,
        reasoning: int = 0,
        cache_read: int = 0,
        cache_write: int = 0,
    ) -> None:
        self.count += 1
        data = {
            "time": {"created": created} if kind == "compaction" else {
                "created": created,
                "streamed": streamed or created + 5_000,
                "completed": (streamed or created + 5_000) + 100,
            },
            "model": {"id": model, "providerID": "oneapi-claude"},
            "tokens": {
                "input": input,
                "output": output,
                "reasoning": reasoning,
                "cache": {"read": cache_read, "write": cache_write},
            },
        }
        self.db.execute(
            "insert into session_message values (?, ?, ?, ?, ?)",
            (f"msg_{self.count}", session, kind, created, json.dumps(data)),
        )
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    def line(
        self,
        session: str,
        t: int,
        key: object,
        *,
        kind: str = "primary",
        status: int = 200,
        backfill: bool = False,
        month: str = "2026-07",
    ) -> None:
        name = f"backfill-{month}.jsonl" if backfill else f"requests-{month}.jsonl"
        with (self.ledger / name).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"t": t, "s": session, "k": kind, "key": key, "st": status}) + "\n")

    def __enter__(self) -> "OpenCodeHome":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.db.close()

    def collect(self) -> dict:
        result = opencode_src.collect_opencode_daily(
            home=self.home,
            timezone="Asia/Shanghai",
            since="2026-07-27",
            until="2026-07-31",
            aliases={"Opus 5.5": "claude-opus-5-5"},
        )
        assert result is not None
        return result


def day_models(result: dict) -> dict[tuple[str, str], dict]:
    return {
        (point["date"], entry["model"]): entry
        for point in result["daily"]
        for entry in point["models"]
    }


def model_tokens(entry: dict) -> int:
    return entry["input"] + entry["output"] + entry["cache_read"] + entry["cache_write"]


class OpenCodeCollectorTests(unittest.TestCase):
    def test_bisect_join_picks_own_line_retries_forks_and_compaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = OpenCodeHome(tmp)
            env.call("parent", BASE, input=20)
            env.call("fork", BASE, input=20)  # fork copy -> counted once
            env.line("parent", BASE + 1_000, 1)
            env.line("parent", BASE + 2_000, 2)
            env.line("parent", BASE + 3_000, 3)  # last 2xx wins -> key3
            env.call("parent", BASE + 10_000, input=40)
            env.line("parent", BASE + 11_000, 3)
            env.line("parent", BASE + 12_000, 1)  # last 2xx wins -> key1 (excluded)
            env.call("parent", BASE + 20_000, input=60)
            env.line("parent", BASE + 21_000, 2)
            env.line("parent", BASE + 22_000, 3, status=403)  # non-2xx ignored
            env.call("parent", BASE + 30_000, kind="compaction", input=80)
            env.line("parent", BASE + 30_500, 1, kind="primary")  # wrong kind
            env.line("parent", BASE + 31_000, 4, kind="compaction")

            result = env.collect()

        stats = result["stats"]
        self.assertEqual([stats[f"key{i}_calls"] for i in range(1, 5)], [1, 1, 1, 1])
        self.assertEqual((stats["calls"], stats["fork_copies"], stats["unattributed_calls"]), (4, 1, 0))
        entry = day_models(result)[("2026-07-29", "claude-opus-5-5")]
        self.assertEqual((entry["requests"], entry["input"], model_tokens(entry)), (3, 160, 190))

    def test_invalid_keys_and_backfill_and_month_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = OpenCodeHome(tmp)
            # Old month file is pruned cleanly without crashing on garbage
            (env.ledger / "requests-2025-01.jsonl").write_text("not-even-read\n", encoding="utf-8")
            env.call("s1", BASE, output=10, reasoning=5)
            env.line("s1", BASE + 1, 2, backfill=True)
            for bad_key in (0, -1, True, 1.5, None):
                env.line("s1", BASE + 2, bad_key)
            env.call("s2", BASE + 60_000)  # unattributed after ledger active before window
            result = env.collect()
        entry = day_models(result)[("2026-07-29", "claude-opus-5-5")]
        self.assertEqual((entry["requests"], entry["output"], model_tokens(entry)), (1, 15, 115))
        self.assertEqual(result["stats"]["backfill_lines"], 1)
        self.assertEqual(result["stats"]["unattributed_after_ledger"], 1)

    def test_missing_opencode_db_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(
                opencode_src.collect_opencode_daily(
                    home=Path(tmp), timezone="Asia/Shanghai", since="2026-07-27", until="2026-07-31"
                )
            )

    def test_gateway_aliases_load_from_pricing_data(self) -> None:
        aliases = load_gateway_aliases()
        self.assertEqual(apply_gateway_alias("Opus 5.5", aliases), "claude-opus-5-5")
        self.assertEqual(apply_gateway_alias("DeepSeek-V4.1-Flash", aliases), "deepseek-v4.1-flash-1017")
        self.assertEqual(apply_gateway_alias("gpt-6.1-sol-满血版", aliases), "gpt-6.1-sol")


class DshAndSourceIsolationTests(unittest.TestCase):
    def _dsh_event(self, t: int, slot: int, *, model: str = "DeepSeek-V4.1-Flash-1214", **tokens) -> dict:
        return {
            "v": 1,
            "id": f"e-{t}-{slot}",
            "t": t,
            "profile": "web",
            "slot": slot,
            "key_id": f"sha256:s{slot}",
            "model": model,
            "purpose": "primary",
            "tokens": {
                "input": tokens.get("input", 0),
                "output": tokens.get("output", 0),
                "cache_read": tokens.get("cache_read", 0),
                "cache_write": tokens.get("cache_write", 0),
                "reasoning": tokens.get("reasoning", 0),
            },
            "ok": True,
        }

    def test_dsh_collects_external_slots_and_skips_invalid_and_primary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(dsh_src.collect_dsh_daily(home=root, timezone="Asia/Shanghai", since="2026-12-15", until="2026-12-18"))
            d = root / ".dsh" / "oneapi-split"
            d.mkdir(parents=True)
            lines = [
                json.dumps(self._dsh_event(stamp(2026, 12, 17, 9), 1, input=9000, output=900)),
                json.dumps(self._dsh_event(stamp(2026, 12, 17, 10), 2, input=100, output=20, cache_read=1000, reasoning=5)),
                json.dumps(self._dsh_event(stamp(2026, 12, 17, 11), 3, input=30, output=10, cache_read=500, cache_write=7)),
                json.dumps(self._dsh_event(stamp(2026, 12, 18, 0, 5), 2, input=20, output=2, cache_read=200)),
                "{broken",
                json.dumps({**self._dsh_event(stamp(2026, 12, 17, 12), 2, input=1), "v": 2}),
            ]
            (d / "usage-2026-12.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
            res = dsh_src.collect_dsh_daily(home=root, timezone="Asia/Shanghai", since="2026-12-15", until="2026-12-18")
        assert res is not None
        self.assertEqual(res["stats"]["primary_calls"], 1)
        self.assertEqual(res["stats"]["external_calls"], 3)
        self.assertEqual(res["stats"]["malformed"], 1)
        self.assertEqual(res["stats"]["ignored"], 1)
        m17 = res["daily"][0]["models"][0]
        self.assertEqual((m17["requests"], m17["input"], m17["output"], m17["cache_read"], m17["cache_write"]), (2, 130, 30, 1500, 7))
        self.assertNotIn("reasoning", m17)

    def test_opencode_and_dsh_are_stored_in_isolated_blocks_without_cross_interference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            env = OpenCodeHome(str(home))
            t17 = stamp(2026, 12, 17, 10)
            env.call("s1", t17, model="DeepSeek-V4.1-Flash-1214", input=50, output=10)
            env.line("s1", t17 + 1_000, 2, month="2026-12")
            dsh_dir = home / ".dsh" / "oneapi-split"
            dsh_dir.mkdir(parents=True)
            (dsh_dir / "usage-2026-12.jsonl").write_text(
                json.dumps(self._dsh_event(t17, 2, input=100, output=20)) + "\n",
                encoding="utf-8",
            )
            data_dir = root / "data"
            update_machine_ledger(
                data_dir, machine_id="m-test", hostname="m-test.local",
                home=home, today="2026-12-18", now_iso="2026-12-18T12:00:00+08:00",
            )
            # Now add a new DSH event while OpenCode drops slightly (simulating OpenCode DB vacuum/loss)
            (dsh_dir / "usage-2026-12.jsonl").write_text(
                json.dumps(self._dsh_event(t17, 2, input=100, output=20)) + "\n"
                + json.dumps(self._dsh_event(t17 + 60_000, 3, input=40, output=5)) + "\n",
                encoding="utf-8",
            )
            env.db.execute("delete from session_message")
            env.db.commit()
            update_machine_ledger(
                data_dir, machine_id="m-test", hostname="m-test.local",
                home=home, today="2026-12-18", now_iso="2026-12-18T13:00:00+08:00",
            )
            stored = json.loads((data_dir / "machines" / "m-test.json").read_text(encoding="utf-8"))
        # OpenCode preserved via high-water, while DSH still grew independently!
        self.assertEqual(stored["external"]["opencode"]["daily"][0]["models"][0]["input"], 50)
        self.assertEqual(stored["external"]["dsh"]["daily"][0]["models"][0]["input"], 140)
        self.assertEqual(stored["external"]["dsh"]["daily"][0]["models"][0]["requests"], 2)


if __name__ == "__main__":
    unittest.main()
