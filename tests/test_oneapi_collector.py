from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from ledger.models import canonical_gateway_name, classify_gateway_owner, quota_to_cny
from ledger.sources import oneapi as oneapi_src


def ok_proc(payload: dict) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], 0, stdout=json.dumps(json.dumps(payload)), stderr="")


class OneApiCollectorTests(unittest.TestCase):
    def test_stats_windows_chunks_over_90_days(self) -> None:
        windows = oneapi_src.stats_windows(dt.date(2026, 7, 1), dt.date(2026, 10, 15))
        self.assertEqual(windows, [
            (dt.date(2026, 7, 1), dt.date(2026, 9, 28)),
            (dt.date(2026, 9, 29), dt.date(2026, 10, 15)),
        ])

    def test_normalize_stats_rows_preserves_unmixed_cache_write_and_validates(self) -> None:
        rows = oneapi_src.normalize_stats_rows(
            [{
                "day": "2026-12-07",
                "model_name": "openai/gpt-6.2-astra",
                "source": "",
                "request_count": 5,
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "cache_read_tokens": 300,
                "cache_write_tokens": 400,
                "quota": 250_000,
            }],
            window_start="2026-12-01",
            window_end="2026-12-10",
        )
        self.assertEqual(rows[0]["cache_read"], 300)
        self.assertEqual(rows[0]["cache_write"], 400)
        self.assertEqual(canonical_gateway_name(rows[0]["model"]), "gpt-6.2-astra")
        self.assertEqual(classify_gateway_owner(rows[0]["model"]), "codex")
        self.assertEqual(quota_to_cny(rows[0]["quota"]), 1.0)

        with self.assertRaises(oneapi_src.OneApiRefreshFailed):
            oneapi_src.normalize_stats_rows(
                [{"day": "2026-12-15", "model_name": "x", "request_count": 1}],
                window_start="2026-12-01",
                window_end="2026-12-10",
            )
        with self.assertRaises(oneapi_src.OneApiRefreshFailed):
            oneapi_src.normalize_stats_rows(
                [{"day": "2026-12-05", "model_name": "x", "prompt_tokens": -1}],
                window_start="2026-12-01",
                window_end="2026-12-10",
            )

    def test_collection_attempts_silent_sso_once_and_verifies_account_consistency(self) -> None:
        responses = [
            subprocess.CompletedProcess([], 0, stdout="", stderr=""),  # open /mine
            ok_proc({"_authenticated": False, "_error_code": "oneapi_reauth_required"}),
            subprocess.CompletedProcess([], 0, stdout="", stderr=""),  # open /log (silent SSO)
            ok_proc({"_authenticated": True, "id": "42", "username": "yupeng"}),
            ok_proc({"_complete": True, "_rows": [{
                "day": "2026-12-18", "model_name": "claude-opus-5-5", "source": "",
                "request_count": 2, "prompt_tokens": 100, "completion_tokens": 10,
                "cache_read_tokens": 50, "cache_write_tokens": 25, "quota": 500_000,
            }]}),
            ok_proc({"_authenticated": True, "id": "42", "username": "yupeng"}),  # post-check
            subprocess.CompletedProcess([], 0, stdout="", stderr=""),  # done
        ]
        with (
            mock.patch.object(oneapi_src, "chrome_use_path", return_value="/fake/chrome-use"),
            mock.patch.object(oneapi_src.subprocess, "run", side_effect=responses),
            mock.patch.dict(os.environ, {"ONEAPI_EXPECTED_USERNAME": "yupeng"}),
        ):
            res = oneapi_src.collect_oneapi_rows(timezone="Asia/Shanghai", since="2026-12-18", until="2026-12-18")
        self.assertTrue(res["silent_sso_attempted"])
        self.assertEqual(len(res["rows"]), 1)
        self.assertEqual(res["rows"][0]["cache_write"], 25)

    def test_account_switch_during_collection_raises_mismatch(self) -> None:
        responses = [
            subprocess.CompletedProcess([], 0, stdout="", stderr=""),  # open /mine
            ok_proc({"_authenticated": True, "id": "42", "username": "yupeng"}),
            ok_proc({"_complete": True, "_rows": []}),
            ok_proc({"_authenticated": True, "id": "99", "username": "other"}),  # switched!
            subprocess.CompletedProcess([], 0, stdout="", stderr=""),  # done
        ]
        with (
            mock.patch.object(oneapi_src, "chrome_use_path", return_value="/fake/chrome-use"),
            mock.patch.object(oneapi_src.subprocess, "run", side_effect=responses),
        ):
            with self.assertRaises(oneapi_src.OneApiAccountMismatch):
                oneapi_src.collect_oneapi_rows(timezone="Asia/Shanghai", since="2026-12-18", until="2026-12-18")

    def test_status_file_records_daily_dedupe_key_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            status_path = Path(tmp) / "oneapi-status.json"
            err = oneapi_src.OneApiReauthRequired("expired", metadata={"silent_sso_attempted": True})
            oneapi_src.write_status_and_notify(status_path=status_path, timezone="Asia/Shanghai", error=err, notify=False)
            payload = json.loads(status_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["status"], "reauth_required")
        self.assertEqual(payload["error_code"], "oneapi_reauth_required")
        self.assertTrue(payload["notification"]["required"])
        self.assertTrue(payload["notification"]["dedupe_key"].startswith("oneapi_reauth_required:"))


    def test_chrome_browser_env_passes_browser_flag(self) -> None:
        responses = [
            subprocess.CompletedProcess([], 0, stdout="", stderr=""),  # open /mine
            ok_proc({"_authenticated": True, "id": "42", "username": "yupeng"}),
            ok_proc({"_complete": True, "_rows": []}),
            ok_proc({"_authenticated": True, "id": "42", "username": "yupeng"}),
            subprocess.CompletedProcess([], 0, stdout="", stderr=""),  # done
        ]
        with (
            mock.patch.object(oneapi_src, "chrome_use_path", return_value="/fake/chrome-use"),
            mock.patch.object(oneapi_src.subprocess, "run", side_effect=responses) as run_mock,
            mock.patch.dict(os.environ, {"ONEAPI_CHROME_BROWSER": "yplmicro@gmail.com"}, clear=False),
        ):
            oneapi_src.collect_oneapi_rows(timezone="Asia/Shanghai", since="2026-12-18", until="2026-12-18")
        self.assertEqual(run_mock.call_count, 5)
        for call in run_mock.call_args_list:
            cmd = call.args[0]
            self.assertEqual(cmd[:3], ["/fake/chrome-use", "--browser", "yplmicro@gmail.com"])
            self.assertEqual(cmd[3], "--session")


if __name__ == "__main__":
    unittest.main()
