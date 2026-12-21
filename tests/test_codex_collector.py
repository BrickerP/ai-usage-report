from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from ledger.sources import codex as codex_src


def token_event(
    ts: str,
    *,
    input_tokens: int,
    cached_input: int,
    output: int,
    reasoning: int | None = 0,
    cumulative: int | None = None,
) -> dict:
    last = {
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_input,
        "output_tokens": output,
    }
    if reasoning is not None:
        last["reasoning_output_tokens"] = reasoning
    info: dict = {"last_token_usage": last}
    if cumulative is not None:
        info["total_token_usage"] = {"total_tokens": cumulative}
    return {"type": "event_msg", "timestamp": ts, "payload": {"type": "token_count", "info": info}}


def turn_context(model: str) -> dict:
    return {"type": "turn_context", "payload": {"model": model, "cwd": "/tmp"}}


def session_meta(session_id: str = "s1", *, parent_id: str | None = None) -> dict:
    payload = {"id": session_id, "cwd": "/tmp"}
    if parent_id:
        payload["parent_thread_id"] = parent_id
    return {"type": "session_meta", "payload": payload}


def write_session(dirpath: Path, name: str, lines: list[dict | str]) -> Path:
    dirpath.mkdir(parents=True, exist_ok=True)
    path = dirpath / name
    with path.open("w", encoding="utf-8") as handle:
        for obj in lines:
            handle.write((obj if isinstance(obj, str) else json.dumps(obj)) + "\n")
    return path


def day_models(result: dict) -> dict[str, dict[str, dict]]:
    return {
        day["date"]: {m["model"]: m for m in day["models"]}
        for day in result["daily"]
    }


def total_tokens(entry: dict) -> int:
    return entry["input"] + entry["output"] + entry["cache_read"] + entry["cache_write"]


class CodexCollectorTests(unittest.TestCase):
    def test_sums_disjoint_components_and_attributes_to_shanghai_day(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            write_session(
                home / ".codex" / "sessions" / "2026" / "08" / "03",
                "rollout-2026-08-03T01-00-00-abc.jsonl",
                [
                    session_meta("s1"),
                    turn_context("gpt-5.6-sol"),
                    {"type": "response_item", "payload": {"text": "x" * 5000}},  # fast-skipped
                    token_event("2026-08-02T17:00:00.000Z", input_tokens=100, cached_input=80, output=10, reasoning=4),
                    token_event("2026-08-02T17:00:01.000Z", input_tokens=200, cached_input=180, output=20, reasoning=6),
                ],
            )
            res = codex_src.collect_codex_daily(home, "Asia/Shanghai")
        self.assertTrue(res["scan_complete"])
        m = day_models(res)["2026-08-03"]["gpt-5.6-sol"]
        self.assertEqual((m["input"], m["cache_read"], m["cache_write"], m["output"], m["reasoning"]), (40, 260, 0, 30, 10))
        self.assertEqual(total_tokens(m), 330)

    def test_deduplicates_same_request_across_parent_and_child(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            sessions = home / ".codex" / "sessions"
            write_session(sessions, "parent.jsonl", [
                session_meta("root"),
                turn_context("gpt-5.6-sol"),
                token_event("2026-08-02T17:00:00.000Z", input_tokens=100, cached_input=80, output=10),
            ])
            write_session(sessions, "child.jsonl", [
                session_meta("child", parent_id="root"),
                turn_context("gpt-5.6-luna"),
                token_event("2026-08-03T01:00:00.000+08:00", input_tokens=100, cached_input=80, output=10),
            ])
            res = codex_src.collect_codex_daily(home, "Asia/Shanghai")
        models = day_models(res)["2026-08-03"]
        self.assertEqual(list(models), ["gpt-5.6-sol"])
        self.assertEqual(total_tokens(models["gpt-5.6-sol"]), 110)

    def test_same_session_keeps_identical_events_without_cumulative_usage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            evt = token_event("2026-08-02T17:00:00.000Z", input_tokens=100, cached_input=80, output=10)
            write_session(home / ".codex" / "sessions", "same.jsonl", [session_meta("same"), turn_context("gpt-5.6-sol"), evt, evt])
            res = codex_src.collect_codex_daily(home, "Asia/Shanghai")
        self.assertEqual(total_tokens(day_models(res)["2026-08-03"]["gpt-5.6-sol"]), 220)

    def test_repeated_cumulative_snapshot_is_not_double_billed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            usage = {"input_tokens": 648_000, "cached_input": 640_000, "output": 225}
            write_session(home / ".codex" / "sessions", "s.jsonl", [
                session_meta(),
                token_event("2026-11-23T01:00:00Z", **usage, cumulative=1_000_000),
                token_event("2026-11-23T01:00:30Z", **usage, cumulative=1_000_000),
            ])
            res = codex_src.collect_codex_daily(home, "Asia/Shanghai")
        m = day_models(res)["2026-11-23"]["unknown"]
        self.assertEqual((m["input"], m["cache_read"], m["output"]), (8_000, 640_000, 225))

    def test_equal_sized_requests_count_when_cumulative_advances_or_resets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            write_session(home / ".codex" / "sessions", "s.jsonl", [
                session_meta(),
                *[
                    token_event(f"2026-11-23T01:00:0{i}Z", input_tokens=100, cached_input=80, output=10, cumulative=c)
                    for i, c in enumerate((110, 220, 110, 110))
                ],
            ])
            res = codex_src.collect_codex_daily(home, "Asia/Shanghai")
        self.assertEqual(total_tokens(day_models(res)["2026-11-23"]["unknown"]), 330)

    def test_replay_after_midnight_uses_pre_window_snapshot_across_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            usage = {"input_tokens": 100, "cached_input": 80, "output": 10}
            write_session(home / ".codex" / "sessions", "resumed.jsonl", [
                session_meta(),
                token_event("2026-11-22T16:00:05Z", **usage, cumulative=110),
                token_event("2026-11-22T16:00:20Z", **usage, cumulative=220),
            ])
            write_session(home / ".codex" / "sessions", "original.jsonl", [
                session_meta(),
                token_event("2026-11-22T15:59:55Z", **usage, cumulative=110),
            ])
            res = codex_src.collect_codex_daily(home, "Asia/Shanghai", since="2026-11-23")
        self.assertEqual(total_tokens(day_models(res)["2026-11-23"]["unknown"]), 110)

    def test_child_copy_of_parent_replay_is_not_billed_again(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            usage = {"input_tokens": 100, "cached_input": 80, "output": 10, "cumulative": 110}
            replay = token_event("2026-11-23T01:00:30Z", **usage)
            write_session(home / ".codex" / "sessions", "root.jsonl", [
                session_meta("root"), token_event("2026-11-23T01:00:00Z", **usage), replay,
            ])
            write_session(home / ".codex" / "sessions", "child.jsonl", [session_meta("child", parent_id="root"), replay])
            res = codex_src.collect_codex_daily(home, "Asia/Shanghai")
        self.assertEqual(total_tokens(day_models(res)["2026-11-23"]["unknown"]), 110)

    def test_keeps_raw_model_name_for_pricing_alias_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            write_session(home / ".codex" / "sessions", "ar.jsonl", [
                session_meta("ar"),
                turn_context("codex-auto-review"),
                token_event("2026-08-02T17:00:00.000Z", input_tokens=100, cached_input=80, output=10),
            ])
            res = codex_src.collect_codex_daily(home, "Asia/Shanghai")
        self.assertIn("codex-auto-review", day_models(res)["2026-08-03"])

    def test_events_before_first_turn_context_inherit_that_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            write_session(home / ".codex" / "sessions", "resumed.jsonl", [
                session_meta("r"),
                token_event("2026-08-02T17:00:00.000Z", input_tokens=100, cached_input=80, output=10),
                turn_context("gpt-5.6-sol"),
                token_event("2026-08-02T17:00:01.000Z", input_tokens=200, cached_input=180, output=20),
            ])
            res = codex_src.collect_codex_daily(home, "Asia/Shanghai")
        models = day_models(res)["2026-08-03"]
        self.assertEqual(list(models), ["gpt-5.6-sol"])
        self.assertEqual(total_tokens(models["gpt-5.6-sol"]), 330)

    def test_corrupt_json_and_truncated_response_line_mark_scan_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            write_session(home / ".codex" / "sessions", "bad.jsonl", [
                session_meta("bad"),
                turn_context("gpt-5.6-sol"),
                '{"type":"response_item","payload":"truncated',
                "not-json",
                token_event("2026-08-02T17:00:00.000Z", input_tokens=100, cached_input=80, output=10),
            ])
            res = codex_src.collect_codex_daily(home, "Asia/Shanghai")
        self.assertFalse(res["scan_complete"])
        self.assertEqual(res["scan_errors"]["invalid_json_lines"], 2)

    def test_invalid_timestamp_marks_scan_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            write_session(home / ".codex" / "sessions", "badts.jsonl", [
                session_meta("badts"),
                turn_context("gpt-5.6-sol"),
                token_event("not-a-timestamp", input_tokens=100, cached_input=80, output=10),
            ])
            res = codex_src.collect_codex_daily(home, "Asia/Shanghai")
        self.assertFalse(res["scan_complete"])
        self.assertEqual(res["scan_errors"]["invalid_timestamps"], 1)
        self.assertEqual(res["daily"], [])

    def test_mtime_pruning_skips_ancient_files_and_keeps_recent_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            old = write_session(home / ".codex" / "sessions", "old-corrupt.jsonl", [
                "definitely-corrupt-json",
            ])
            # Set mtime to Jan 2026 (far older than since=2026-08-03 - 1d)
            os.utime(old, (1767225600, 1767225600))
            write_session(home / ".codex" / "sessions", "recent.jsonl", [
                session_meta("recent"),
                turn_context("gpt-5.6-sol"),
                token_event("2026-08-03T02:00:00.000Z", input_tokens=100, cached_input=80, output=10),
            ])
            res = codex_src.collect_codex_daily(home, "Asia/Shanghai", since="2026-08-03", until="2026-08-03")
        self.assertTrue(res["scan_complete"])
        self.assertEqual(total_tokens(day_models(res)["2026-08-03"]["gpt-5.6-sol"]), 110)

    def test_reasoning_partial_flagged_when_reasoning_missing_on_nonzero_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            write_session(home / ".codex" / "sessions", "partial.jsonl", [
                session_meta("p"),
                turn_context("gpt-5.6-sol"),
                token_event("2026-08-03T02:00:00.000Z", input_tokens=100, cached_input=80, output=10, reasoning=3),
                token_event("2026-08-03T02:01:00.000Z", input_tokens=100, cached_input=80, output=10, reasoning=None),
            ])
            res = codex_src.collect_codex_daily(home, "Asia/Shanghai")
        m = day_models(res)["2026-08-03"]["gpt-5.6-sol"]
        self.assertEqual(m["reasoning"], 3)
        self.assertTrue(m.get("reasoning_partial"))


if __name__ == "__main__":
    unittest.main()
