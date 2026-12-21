from __future__ import annotations

import json
import os
import platform
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from ledger.sources import cursor as cursor_api

ENCRYPTED_TOKEN = "cursor-safe-storage:v1:djEwLHByF9nOforlDqsAo03dhlBvXx9FGVKQ3MSD5GiCyig="


def write_state(home: Path, token: str) -> None:
    db_dir = home / "Library" / "Application Support" / "Cursor" / "User" / "globalStorage"
    db_dir.mkdir(parents=True)
    with closing(sqlite3.connect(db_dir / "state.vscdb")) as conn:
        conn.execute("create table ItemTable (key text unique on conflict replace, value blob)")
        conn.execute("insert into ItemTable values (?, ?)", ("cursorAuth/accessToken", token))
        conn.commit()


def keychain(returncode: int, secret: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], returncode, stdout=secret, stderr="")


class SafeStorageAndProxyTests(unittest.TestCase):
    @unittest.skipUnless(platform.system() == "Darwin", "CommonCrypto Safe Storage decryption is macOS-only")
    def test_encrypted_token_is_decrypted_with_keychain_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            write_state(home, ENCRYPTED_TOKEN)
            with mock.patch.object(cursor_api.subprocess, "run", return_value=keychain(0, "test-secret\n")) as run:
                state = cursor_api.read_cursor_state(home)
        self.assertEqual(state["access_token"], "header.payload.signature")
        self.assertEqual(run.call_args.args[0][0], "/usr/bin/security")
        self.assertNotIn("token_error", state)

    def test_unreadable_keychain_secret_leaves_no_token_and_reports_reason(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            write_state(home, ENCRYPTED_TOKEN)
            with mock.patch.object(cursor_api.subprocess, "run", return_value=keychain(51)):
                state = cursor_api.read_cursor_state(home)
        self.assertEqual(state["access_token"], "")
        self.assertIn("could not be decrypted", state["token_error"])

    def test_plain_token_skips_keychain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            write_state(home, "plain.jwt.token")
            with mock.patch.object(cursor_api.subprocess, "run") as run:
                state = cursor_api.read_cursor_state(home)
        self.assertEqual(state["access_token"], "plain.jwt.token")
        run.assert_not_called()

    def test_https_proxy_dropped_and_http_proxy_kept(self) -> None:
        with mock.patch.dict(os.environ, {"https_proxy": "https://proxy.example:8891", "http_proxy": "http://proxy.example:8080"}, clear=True):
            client = cursor_api.CursorClient("token", "3.29", "")
        handler = next(h for h in client.opener.handlers if isinstance(h, cursor_api.request.ProxyHandler))
        self.assertNotIn("https", handler.proxies)
        self.assertEqual(handler.proxies["http"], "http://proxy.example:8080")


class PaginationAndAggregationTests(unittest.TestCase):
    def _event(self, ts_ms: int, *, model: str = "claude-4", inp: int = 10, outp: int = 5, cr: int = 20, cw: int = 0, cents: object = 12.5) -> dict:
        row: dict = {
            "timestamp": str(ts_ms),
            "model": model,
            "tokenUsage": {"inputTokens": inp, "outputTokens": outp, "cacheReadTokens": cr, "cacheWriteTokens": cw},
        }
        if cents is not None:
            row["chargedCents"] = cents
        return row

    def test_empty_object_response_is_complete_zero_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            write_state(home, "plain.jwt.token")
            with mock.patch.object(cursor_api.CursorClient, "dashboard", return_value=(200, {}, b"{}")):
                res = cursor_api.collect_cursor_daily(home, "Asia/Shanghai", start_ms=1_780_000_000_000, end_ms=1_780_086_400_000)
        self.assertTrue(res["complete"])
        self.assertEqual(res["daily"], [])

    def test_pagination_shift_retries_and_succeeds_on_stable_pass(self) -> None:
        ts = 1_780_000_000_000
        responses = [
            # Attempt 1: page 1 says 2, page 2 shifts to 3 -> triggers retry
            (200, {}, json.dumps({"totalUsageEventsCount": 2, "usageEventsDisplay": [self._event(ts)]}).encode()),
            (200, {}, json.dumps({"totalUsageEventsCount": 3, "usageEventsDisplay": [self._event(ts + 1000)]}).encode()),
            # Attempt 2: consistent count=2 across 2 pages
            (200, {}, json.dumps({"totalUsageEventsCount": 2, "usageEventsDisplay": [self._event(ts, cents=100)]}).encode()),
            (200, {}, json.dumps({"totalUsageEventsCount": 2, "usageEventsDisplay": [self._event(ts + 1000, cents=50)]}).encode()),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            write_state(home, "plain.jwt.token")
            with mock.patch.object(cursor_api.CursorClient, "dashboard", side_effect=responses):
                res = cursor_api.collect_cursor_daily(home, "Asia/Shanghai", start_ms=ts, end_ms=ts + 86_400_000, page_size=1)
        self.assertTrue(res["complete"])
        self.assertEqual(len(res["daily"]), 1)
        self.assertAlmostEqual(res["daily"][0]["cost"], 1.5)
        self.assertEqual(res["daily"][0]["tokens"], 70)

    def test_missing_charged_cents_or_total_count_marks_incomplete(self) -> None:
        ts = 1_780_000_000_000
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            write_state(home, "plain.jwt.token")
            body = json.dumps({"totalUsageEventsCount": 1, "usageEventsDisplay": [self._event(ts, cents=None)]}).encode()
            with mock.patch.object(cursor_api.CursorClient, "dashboard", return_value=(200, {}, body)):
                res = cursor_api.collect_cursor_daily(home, "Asia/Shanghai", start_ms=ts, end_ms=ts + 86_400_000)
            self.assertFalse(res["complete"])
            self.assertEqual(res["daily"], [])

            no_count = json.dumps({"usageEventsDisplay": [self._event(ts)]}).encode()
            with mock.patch.object(cursor_api.CursorClient, "dashboard", return_value=(200, {}, no_count)):
                res2 = cursor_api.collect_cursor_daily(home, "Asia/Shanghai", start_ms=ts, end_ms=ts + 86_400_000)
            self.assertFalse(res2["complete"])

    def test_redacted_error_summary_strips_secrets_and_bounds_length(self) -> None:
        summary = cursor_api.redacted_error_summary(
            {"code": "unauth", "email": "me@example.com", "accessToken": "tok-123", "msg": "Bearer abc.def " + "x" * 2000},
            token="tok-123",
            email="me@example.com",
            limit=200,
        )
        self.assertNotIn("tok-123", summary)
        self.assertNotIn("me@example.com", summary)
        self.assertNotIn("abc.def", summary)
        self.assertLessEqual(len(summary), 220)


if __name__ == "__main__":
    unittest.main()
