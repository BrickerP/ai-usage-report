from __future__ import annotations

import importlib.util
import io
import inspect
import json
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


oneapi_usage = load_module(
    "oneapi_usage_under_test",
    ROOT / "scripts" / "oneapi_usage.py",
)
usage_report = load_module(
    "usage_pipeline_oneapi_test",
    ROOT / "scripts" / "usage_pipeline.py",
)


def row(
    model: str,
    *,
    date: str = "2026-07-29",
    source: str = "",
    requests: int = 1,
    prompt: int = 0,
    output: int = 0,
    cache_read: int = 0,
    cache_write: int = 0,
    quota: int = 0,
) -> dict:
    """A normalized /api/mine/usage_statistics day x model x source row."""
    return {
        "date": date,
        "model_name": model,
        "source": source,
        "requests": requests,
        "input": prompt,
        "output": output,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "quota": quota,
    }


def stats_row(model: str, **values) -> dict:
    """The same row as the gateway returns it."""
    normalized = row(model, **values)
    return {
        "day": normalized["date"],
        "model_name": normalized["model_name"],
        "source": normalized["source"],
        "request_count": normalized["requests"],
        "prompt_tokens": normalized["input"],
        "completion_tokens": normalized["output"],
        "cache_read_tokens": normalized["cache_read"],
        "cache_write_tokens": normalized["cache_write"],
        "quota": normalized["quota"],
    }


def browser_completed(payload: dict, *, returncode: int = 0, stderr: str = ""):
    return subprocess.CompletedProcess(
        [],
        returncode,
        stdout=json.dumps(json.dumps(payload)),
        stderr=stderr,
    )


def auth_completed(*, user_id=10, username="sample-user", error_code=""):
    return browser_completed({
        "_authenticated": not error_code,
        "_error_code": error_code,
        "id": user_id,
        "username": username,
    })


class OneApiExclusiveAggregationTests(unittest.TestCase):
    def test_splits_codex_and_claude_into_own_series_and_keeps_other_models(self):
        result = oneapi_usage.aggregate_rows(
            [
                row("gpt-5.6-sol", prompt=100, quota=1000),
                row("openai/o4-mini", prompt=200, quota=2000),
                row("claude-opus-5", prompt=300, quota=3000),
                row("grok-4.5", prompt=400, quota=4000),
                row("deepseek-v4-flash", cache_read=500, quota=5000),
                row("anthropic.claude-opus-5", prompt=600, quota=6000),
                row("openai.gpt-5.6-sol", prompt=700, quota=7000),
                row("provider.o3", prompt=800, quota=8000),
                row("provider.deepseek-v4", prompt=50, quota=500),
            ],
            timezone="Asia/Shanghai",
            window_start="2026-07-29",
            window_end="2026-07-29",
        )

        self.assertEqual(result["totals"]["total_tokens"], 950)
        self.assertEqual(result["totals"]["requests"], 3)
        self.assertEqual(
            [row["model"] for row in result["daily_timeline"][0]["model_breakdowns"]],
            ["deepseek-v4-flash", "grok-4.5", "provider.deepseek-v4"],
        )
        self.assertEqual(result["excluded"], {})
        self.assertEqual(result["codex"]["totals"]["requests"], 4)
        self.assertEqual(result["codex"]["totals"]["total_tokens"], 1800)
        self.assertEqual(
            result["claude"]["totals"]["requests"],
            2,
        )
        self.assertEqual(
            result["claude"]["totals"]["total_tokens"],
            900,
        )
        self.assertEqual(result["included_request_count"], 9)

    def test_codex_series_folds_gateway_cache_write_into_cache_read(self):
        result = oneapi_usage.aggregate_rows(
            [row("gpt-5.6-sol", prompt=10, cache_write=5, quota=1000)],
            timezone="Asia/Shanghai",
            window_start="2026-07-29",
            window_end="2026-07-29",
        )
        point = result["codex"]["daily_timeline"][0]
        self.assertEqual(point["tokens"], 15)
        self.assertEqual(point["input"], 10)
        self.assertEqual(point["cache_read"], 5)
        self.assertEqual(point["output"], 0)
        model = point["model_breakdowns"][0]
        self.assertEqual(model["cache_read_tokens"], 5)
        self.assertEqual(model["cache_write_tokens"], 0)
        self.assertEqual(model["total_tokens"], 15)

    def test_provider_prefixed_owned_models_have_stable_canonical_names(self):
        cases = {
            "anthropic.claude-opus-5": ("claude", "claude-opus-5"),
            "openai/gpt-5.6-sol": ("codex", "gpt-5.6-sol"),
            "gateway:codex-mini": ("codex", "codex-mini"),
            "provider.o3": ("codex", "o3"),
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(
                    (
                        oneapi_usage.classify_model(raw),
                        oneapi_usage.canonical_model_name(raw),
                    ),
                    expected,
                )

        for residual in ("claudette-v1", "gptx-1", "provider.oasis-v2"):
            with self.subTest(residual=residual):
                self.assertEqual(oneapi_usage.classify_model(residual), "oneapi")

    def test_snapshot_metadata_is_account_scoped_complete_and_content_stable(self):
        records = [
            row("DeepSeek-V4", prompt=10, quota=100),
            row("Grok-4.5", output=20, quota=200),
        ]
        first = oneapi_usage.aggregate_rows(
            records,
            timezone="Asia/Shanghai",
            window_start="2026-07-27",
            window_end="2026-07-31",
        )
        reordered = oneapi_usage.aggregate_rows(
            list(reversed(records)),
            timezone="Asia/Shanghai",
            window_start="2026-07-27",
            window_end="2026-07-31",
        )

        self.assertEqual(first["snapshot_id"], reordered["snapshot_id"])
        self.assertRegex(first["snapshot_id"], r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(first["scope"]["kind"], "account")
        self.assertEqual(first["scope"]["scope_id"], "oneapi:self")
        self.assertEqual(
            first["ownership_rule_version"],
            oneapi_usage.OWNERSHIP_RULE_VERSION,
        )
        self.assertEqual(
            first["window"],
            {
                "start": "2026-07-27",
                "end": "2026-07-31",
                "timezone": "Asia/Shanghai",
                "calendar_days": 5,
                "complete": True,
            },
        )
        captured = first["captured_at"]
        self.assertRegex(captured, r"[+-]\d\d:\d\d$")
        models = first["daily_timeline"][0]["model_breakdowns"]
        self.assertEqual(models[0]["canonical_model"], "grok-4.5")
        self.assertEqual(models[0]["raw_model"], "Grok-4.5")
        self.assertEqual(
            models[0]["ownership_rule_version"],
            oneapi_usage.OWNERSHIP_RULE_VERSION,
        )

        changed = oneapi_usage.aggregate_rows(
            [row("DeepSeek-V4", prompt=11, quota=100), records[1]],
            timezone="Asia/Shanghai",
            window_start="2026-07-27",
            window_end="2026-07-31",
        )
        self.assertNotEqual(first["snapshot_id"], changed["snapshot_id"])

    def test_quota_conversion_uses_oneapi_display_unit(self):
        self.assertAlmostEqual(oneapi_usage.quota_to_cny(212_468), 0.849872)
        self.assertAlmostEqual(oneapi_usage.quota_to_usd(212_468), 0.11898208)

    def test_empty_model_is_counted_once_as_unclassified(self):
        result = oneapi_usage.aggregate_rows(
            [row("", prompt=123, quota=456)],
            timezone="Asia/Shanghai",
            window_start="2026-07-29",
            window_end="2026-07-29",
        )

        self.assertEqual(result["totals"]["total_tokens"], 123)
        self.assertEqual(result["unclassified"]["requests"], 1)
        self.assertEqual(result["included_request_count"], 1)
        self.assertEqual(result["daily_timeline"][0]["model_breakdowns"][0]["model"], "unclassified")
        self.assertEqual(result["totals"]["quota"], 456)

    def test_daily_cost_is_derived_from_filtered_quota(self):
        result = oneapi_usage.aggregate_rows(
            [
                row("claude-opus-5", prompt=100, quota=250_000),
                row("deepseek-v4-flash", prompt=100, quota=250_000),
            ],
            timezone="Asia/Shanghai",
            window_start="2026-07-29",
            window_end="2026-07-29",
        )

        day = result["daily_timeline"][0]
        self.assertEqual(day["quota"], 250_000)
        self.assertAlmostEqual(day["cost_cny"], 1.0)
        self.assertAlmostEqual(day["cost_usd"], 0.14)


class OneApiBrowserCollectionTests(unittest.TestCase):
    def test_default_collection_window_is_31_calendar_days(self):
        default = inspect.signature(oneapi_usage.collect_oneapi).parameters[
            "days"
        ].default
        self.assertEqual(default, 31)
        self.assertEqual(oneapi_usage.DEFAULT_DAYS, 31)

        with self.assertRaisesRegex(ValueError, "at least 1"):
            oneapi_usage.collect_oneapi(days=0)

    def test_collection_requires_gateway_calendar_days(self):
        with self.assertRaisesRegex(ValueError, "Asia/Shanghai calendar days"):
            oneapi_usage.collect_oneapi(timezone="UTC")

    def test_explicit_chrome_use_precedes_path_and_local_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            explicit = home / "explicit-chrome-use"
            path_candidate = home / "path-chrome-use"
            fallback = home / ".local" / "bin" / "chrome-use"
            fallback.parent.mkdir(parents=True)
            for candidate in (explicit, path_candidate, fallback):
                candidate.write_text("#!/bin/sh\n", encoding="utf-8")
                candidate.chmod(0o755)

            with (
                mock.patch.dict(
                    oneapi_usage.os.environ,
                    {"CHROME_USE_BIN": str(explicit)},
                    clear=False,
                ),
                mock.patch.object(
                    oneapi_usage.shutil,
                    "which",
                    return_value=str(path_candidate),
                ),
                mock.patch.object(oneapi_usage.Path, "home", return_value=home),
            ):
                self.assertEqual(oneapi_usage.chrome_use_path(), str(explicit))

    def test_explicit_chrome_use_must_be_executable(self):
        with tempfile.TemporaryDirectory() as tmp:
            explicit = Path(tmp) / "chrome-use"
            explicit.write_text("#!/bin/sh\n", encoding="utf-8")
            explicit.chmod(0o644)

            with mock.patch.dict(
                oneapi_usage.os.environ,
                {"CHROME_USE_BIN": str(explicit)},
                clear=False,
            ):
                with self.assertRaisesRegex(
                    RuntimeError,
                    "CHROME_USE_BIN is not executable",
                ):
                    oneapi_usage.chrome_use_path()

    def test_chrome_use_falls_back_to_executable_in_local_bin(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            invalid_path_entry = home / "path-chrome-use"
            invalid_path_entry.write_text("#!/bin/sh\n", encoding="utf-8")
            invalid_path_entry.chmod(0o644)
            fallback = home / ".local" / "bin" / "chrome-use"
            fallback.parent.mkdir(parents=True)
            fallback.write_text("#!/bin/sh\n", encoding="utf-8")
            fallback.chmod(0o755)

            with (
                mock.patch.dict(
                    oneapi_usage.os.environ,
                    {"CHROME_USE_BIN": ""},
                    clear=False,
                ),
                mock.patch.object(
                    oneapi_usage.shutil,
                    "which",
                    return_value=str(invalid_path_entry),
                ),
                mock.patch.object(oneapi_usage.Path, "home", return_value=home),
            ):
                self.assertEqual(oneapi_usage.chrome_use_path(), str(fallback))

    def test_chrome_use_uses_executable_from_path_before_local_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            path_candidate = home / "path-chrome-use"
            fallback = home / ".local" / "bin" / "chrome-use"
            fallback.parent.mkdir(parents=True)
            for candidate in (path_candidate, fallback):
                candidate.write_text("#!/bin/sh\n", encoding="utf-8")
                candidate.chmod(0o755)

            with (
                mock.patch.dict(
                    oneapi_usage.os.environ,
                    {"CHROME_USE_BIN": ""},
                    clear=False,
                ),
                mock.patch.object(
                    oneapi_usage.shutil,
                    "which",
                    return_value=str(path_candidate),
                ),
                mock.patch.object(oneapi_usage.Path, "home", return_value=home),
            ):
                self.assertEqual(
                    oneapi_usage.chrome_use_path(),
                    str(path_candidate),
                )

    def test_chrome_use_reports_all_search_locations_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with (
                mock.patch.dict(
                    oneapi_usage.os.environ,
                    {"CHROME_USE_BIN": ""},
                    clear=False,
                ),
                mock.patch.object(oneapi_usage.shutil, "which", return_value=None),
                mock.patch.object(oneapi_usage.Path, "home", return_value=home),
            ):
                with self.assertRaisesRegex(
                    RuntimeError,
                    r"set CHROME_USE_BIN.*add chrome-use to PATH.*\.local/bin/chrome-use",
                ):
                    oneapi_usage.chrome_use_path()

    @contextmanager
    def browser(self, *responses):
        ok = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with (
            mock.patch.dict(oneapi_usage.os.environ, {"ONEAPI_EXPECTED_USERNAME": "sample-user"}),
            mock.patch.object(oneapi_usage, "chrome_use_path", return_value="/usr/bin/true"),
            mock.patch.object(oneapi_usage.subprocess, "run", side_effect=[ok, *responses, ok]) as run,
            mock.patch.object(oneapi_usage.time, "sleep"),
        ):
            yield run

    def run_collection(self, browser_result: dict, **window):
        with self.browser(auth_completed(), browser_completed(browser_result), auth_completed()):
            return oneapi_usage.collect_oneapi(timezone="Asia/Shanghai", **window)

    def test_collection_uses_a_private_tab_group_in_live_chrome(self):
        stats = browser_completed({
            "_complete": True,
            "_rows": [stats_row("deepseek-v4-flash", prompt=100, quota=250_000)],
        })
        with self.browser(auth_completed(), stats, auth_completed()) as run:
            result = oneapi_usage.collect_oneapi(since="2026-07-29", until="2026-07-29")

        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual([cmd[3] for cmd in commands], ["open", "eval", "eval", "eval", "done"])
        self.assertEqual(commands[0][-1], oneapi_usage.ONEAPI_BASE + "/mine")
        for command in commands:
            self.assertEqual(command[1], "--session")
            self.assertEqual(command[2], commands[0][2])
            self.assertNotIn("--launch", command)
            self.assertNotIn("--state", command)
        for call in run.call_args_list[1:4]:
            self.assertIn("window.location.origin", call.kwargs["input"])
            self.assertIn("mode: 'same-origin'", call.kwargs["input"])
        self.assertIn(
            "/api/mine/usage_statistics?start_time=2026-07-29&end_time=2026-07-29",
            run.call_args_list[2].kwargs["input"],
        )
        self.assertEqual(result["totals"]["total_tokens"], 100)
        self.assertEqual(result["rows"], [row("deepseek-v4-flash", prompt=100, quota=250_000)])
        self.assertEqual(result["scope"]["endpoint"], "/api/mine/usage_statistics")
        self.assertTrue(result["complete"])
        self.assertFalse(result["session_health"]["silent_sso_attempted"])
        self.assertNotIn("sample-user", json.dumps(result))
        status = oneapi_usage.successful_status_metadata(result, timezone="Asia/Shanghai")
        self.assertEqual(status["status"], "fresh")
        self.assertFalse(status["notification"]["required"])

    def test_incomplete_browser_result_is_rejected_instead_of_published(self):
        with self.assertRaisesRegex(oneapi_usage.OneApiRefreshFailed, "incomplete"):
            self.run_collection(
                {"_complete": False, "_rows": [stats_row("deepseek-v4-flash", prompt=100)]},
                since="2026-07-29",
                until="2026-07-29",
            )

    def test_statistics_window_is_one_request_with_all_sources(self):
        result = self.run_collection(
            {
                "_complete": True,
                "_rows": [
                    stats_row("deepseek-v4-flash", date="2026-07-28", requests=3, prompt=100, quota=1000),
                    stats_row("deepseek-v4-flash", date="2026-07-29", source="ducc", requests=2, prompt=200, quota=2000),
                    stats_row("claude-opus-5-5", date="2026-07-29", requests=4, prompt=50, output=5, quota=500),
                ],
            },
            since="2026-07-28",
            until="2026-07-29",
        )

        self.assertEqual(result["request_count"], 9)
        self.assertEqual(result["window"]["calendar_days"], 2)
        self.assertEqual(
            [(point["date"], point["requests"], point["tokens"]) for point in result["daily_timeline"]],
            [("2026-07-28", 3, 100), ("2026-07-29", 2, 200)],
        )
        self.assertEqual(result["claude"]["totals"]["requests"], 4)
        self.assertEqual(len(result["rows"]), 3)

    def test_window_longer_than_90_days_is_fetched_as_consecutive_requests(self):
        first = browser_completed({
            "_complete": True,
            "_rows": [stats_row("claude-opus-5-5", date="2026-08-13", prompt=10)],
        })
        second = browser_completed({
            "_complete": True,
            "_rows": [stats_row("claude-opus-5-5", date="2026-11-20", prompt=20)],
        })
        with self.browser(auth_completed(), first, second, auth_completed()) as run:
            result = oneapi_usage.collect_oneapi(since="2026-08-13", until="2026-11-20")

        requests = [call.kwargs["input"] for call in run.call_args_list[2:4]]
        self.assertIn("start_time=2026-08-13&end_time=2026-11-10", requests[0])
        self.assertIn("start_time=2026-11-11&end_time=2026-11-20", requests[1])
        self.assertEqual(result["window"]["calendar_days"], 100)
        self.assertEqual(result["claude"]["totals"]["total_tokens"], 30)

    def test_statistics_row_outside_the_window_is_rejected(self):
        with self.assertRaisesRegex(oneapi_usage.OneApiRefreshFailed, "outside"):
            self.run_collection(
                {"_complete": True, "_rows": [stats_row("grok-4.5", date="2026-07-30", prompt=1)]},
                since="2026-07-29",
                until="2026-07-29",
            )

    def test_statistics_row_with_invalid_counts_is_rejected(self):
        broken = stats_row("grok-4.5", prompt=1)
        broken["prompt_tokens"] = -1
        with self.assertRaisesRegex(oneapi_usage.OneApiRefreshFailed, "prompt_tokens"):
            self.run_collection(
                {"_complete": True, "_rows": [broken]},
                since="2026-07-29",
                until="2026-07-29",
            )

    def test_statistics_error_code_raises_the_matching_collector_error(self):
        with self.assertRaises(oneapi_usage.OneApiReauthRequired):
            self.run_collection(
                {"_error_code": "oneapi_reauth_required"},
                since="2026-07-29",
                until="2026-07-29",
            )

    def test_initial_auth_failure_attempts_silent_sso_once_then_succeeds(self):
        expired = auth_completed(error_code="oneapi_reauth_required")
        redirect = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        stats = browser_completed({
            "_complete": True,
            "_rows": [stats_row("grok-4.5", prompt=10)],
        })
        with self.browser(expired, redirect, expired, auth_completed(), stats, auth_completed()) as run:
            result = oneapi_usage.collect_oneapi(since="2026-07-29", until="2026-07-29")

        self.assertEqual(
            [call.args[0][-1] for call in run.call_args_list if call.args[0][3] == "open"],
            [oneapi_usage.ONEAPI_BASE + "/mine", oneapi_usage.ONEAPI_BASE + "/log"],
        )
        self.assertTrue(result["session_health"]["silent_sso_attempted"])

    def test_reauth_required_after_one_silent_sso_attempt(self):
        expired = auth_completed(error_code="oneapi_reauth_required")
        redirect = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with self.browser(expired, redirect, *([expired] * 5)) as run:
            with self.assertRaises(oneapi_usage.OneApiReauthRequired) as raised:
                oneapi_usage.collect_oneapi(since="2026-07-29", until="2026-07-29")

        self.assertTrue(raised.exception.metadata["silent_sso_attempted"])
        self.assertEqual(sum(c.args[0][-1] == oneapi_usage.ONEAPI_BASE + "/log" for c in run.call_args_list), 1)
        self.assertEqual(run.call_args_list[-1].args[0][-1], "done")

    def test_network_auth_failure_does_not_attempt_silent_sso(self):
        with self.browser(auth_completed(error_code="oneapi_network_unavailable")) as run:
            with self.assertRaises(oneapi_usage.OneApiNetworkUnavailable):
                oneapi_usage.collect_oneapi(days=1)

        self.assertEqual([c.args[0][3] for c in run.call_args_list], ["open", "eval", "done"])

    def test_missing_identity_cannot_replace_the_account_snapshot(self):
        with self.browser(auth_completed(username="")) as run:
            with self.assertRaises(oneapi_usage.OneApiRefreshFailed):
                oneapi_usage.collect_oneapi(days=1)
        self.assertEqual([c.args[0][3] for c in run.call_args_list], ["open", "eval", "done"])

    def test_unexpected_profile_rejects_collection_before_fetching_statistics(self):
        with self.browser(auth_completed(username="another-user")) as run:
            with self.assertRaises(oneapi_usage.OneApiAccountMismatch) as raised:
                oneapi_usage.collect_oneapi(days=1)
        self.assertEqual([c.args[0][3] for c in run.call_args_list], ["open", "eval", "done"])
        status = oneapi_usage.failed_status_metadata(raised.exception, timezone="Asia/Shanghai")
        self.assertEqual(status["error_code"], "oneapi_account_mismatch")
        self.assertNotIn("another-user", str(raised.exception) + json.dumps(status))

    def test_profile_switch_during_collection_discards_snapshot(self):
        stats = browser_completed({"_complete": True, "_rows": [stats_row("grok-4.5", prompt=10)]})
        with self.browser(auth_completed(), stats, auth_completed(user_id=11)) as run:
            with self.assertRaises(oneapi_usage.OneApiAccountMismatch):
                oneapi_usage.collect_oneapi(since="2026-07-29", until="2026-07-29")
        self.assertEqual(run.call_args_list[-1].args[0][-1], "done")

    def test_daemon_failure_has_distinct_code_without_raw_stderr(self):
        failure = subprocess.CompletedProcess(
            [], 1, stdout="", stderr="Failed to connect to daemon token=must-not-escape",
        )
        with (
            mock.patch.object(oneapi_usage.subprocess, "run", return_value=failure),
            mock.patch.object(oneapi_usage, "chrome_use_path", return_value="/usr/bin/false"),
        ):
            with self.assertRaises(oneapi_usage.OneApiBrowserUnavailable) as raised:
                oneapi_usage.collect_oneapi(days=1)

        self.assertEqual(raised.exception.error_code, "oneapi_browser_unavailable")
        self.assertNotIn("must-not-escape", str(raised.exception))

    def test_reauth_status_requests_one_daily_deduplicated_notification(self):
        error = oneapi_usage.OneApiReauthRequired(
            "One API authentication check failed",
            metadata={"silent_sso_attempted": True},
        )
        status = oneapi_usage.failed_status_metadata(
            error,
            timezone="Asia/Shanghai",
        )

        self.assertEqual(status["status"], "reauth_required")
        self.assertEqual(status["error_code"], "oneapi_reauth_required")
        self.assertTrue(status["notification"]["required"])
        self.assertRegex(
            status["notification"]["dedupe_key"],
            r"^oneapi_reauth_required:\d{4}-\d{2}-\d{2}$",
        )
        self.assertNotIn("cookie", json.dumps(status).lower())
        self.assertNotIn("token", json.dumps(status).lower())

    def test_failed_collection_status_requests_daily_deduplicated_notification(self):
        for error_cls in (
            oneapi_usage.OneApiBrowserUnavailable,
            oneapi_usage.OneApiNetworkUnavailable,
            oneapi_usage.OneApiRefreshFailed,
        ):
            with self.subTest(error_code=error_cls.error_code):
                error = error_cls("collection failed")
                status = oneapi_usage.failed_status_metadata(
                    error,
                    timezone="Asia/Shanghai",
                )
                self.assertEqual(status["status"], "failed")
                self.assertEqual(status["error_code"], error_cls.error_code)
                self.assertTrue(status["notification"]["required"])
                self.assertRegex(
                    status["notification"]["dedupe_key"],
                    rf"^{error_cls.error_code}:\d{{4}}-\d{{2}}-\d{{2}}$",
                )
                self.assertNotIn("cookie", json.dumps(status).lower())
                self.assertNotIn("token", json.dumps(status).lower())


class OneApiPublishFlowTests(unittest.TestCase):
    def test_account_snapshot_is_atomic_31_day_and_collected_after_pull(self):
        source = (ROOT / "scripts" / "publish.sh").read_text(encoding="utf-8")
        main = source.index("# Capture local sources before touching the network")
        recover = source.index("\nrecover_leftover_generated_git_state", main)
        pull = source.index("\npull_latest", main)
        collect = source.index("collect_oneapi_cache", pull)
        merge = source.index("remerge_usage", collect)

        self.assertLess(recover, pull)
        self.assertLess(pull, collect)
        self.assertLess(collect, merge)
        self.assertIn("backup_local_machine_fragment", source)
        self.assertIn("sidecar backup", source)
        self.assertIn("--skip-oneapi-live", source)
        self.assertNotIn("passing the existing One API cache", source)
        self.assertIn("--days 31", source)
        self.assertIn('--status-out "$ONEAPI_STATUS_PATH"', source)
        self.assertNotIn("ONEAPI_STATE_PATH", source)
        self.assertNotIn("--state-path", source)
        self.assertIn("mktemp", source)
        self.assertIn('mv -f -- "$temp_path" "$cache_path"', source)
        self.assertNotIn('> "$cache_path"', source)
        self.assertNotIn('rm -f "$cache_path"', source)


class OneApiReconciliationTests(unittest.TestCase):
    def prior_row(self, date_key: str, tokens: int, cost: float) -> dict:
        row = usage_report.empty_daily_row(date_key)
        row.update(
            {
                "oneapi_tokens": tokens,
                "oneapi_input": tokens,
                "oneapi_cost": cost,
                "oneapi_requests": 1,
            }
        )
        return row

    def account_snapshot(self, rows: list[dict]) -> dict:
        snapshot = oneapi_usage.aggregate_rows(
            rows,
            timezone="Asia/Shanghai",
            window_start="2026-07-27",
            window_end="2026-07-31",
        )
        snapshot["captured_at"] = "2026-07-31T12:00:00+08:00"
        snapshot["rows"] = rows
        return snapshot

    def test_complete_cache_must_satisfy_snapshot_contract(self):
        snapshot = self.account_snapshot([row("deepseek-v4", prompt=10, quota=100)])

        self.assertIs(
            usage_report.validate_oneapi_snapshot(
                snapshot,
                timezone="Asia/Shanghai",
                today="2026-07-31",
                calendar_days=5,
            ),
            snapshot,
        )

        for broken_rows, message in (
            (None, "no account rows"),
            ([{**row("deepseek-v4", prompt=10, quota=100), "estimated": True}], "rows are invalid"),
            ([row("deepseek-v4", date="2026-07-20", prompt=10, quota=100)], "rows are invalid"),
            ([row("deepseek-v4", requests=2, prompt=10, quota=100)], "row count mismatch"),
        ):
            with self.subTest(message=message):
                broken = dict(snapshot)
                broken["rows"] = broken_rows
                with self.assertRaisesRegex(ValueError, message):
                    usage_report.validate_oneapi_snapshot(
                        broken,
                        timezone="Asia/Shanghai",
                        today="2026-07-31",
                        calendar_days=5,
                    )

    def key2_fragment(self, machine_id: str, points: list[dict]) -> dict:
        return {
            "machine_id": machine_id,
            "daily": [],
            "oneapi_key2": {
                "version": 1,
                "daily": [
                    {
                        "date": point["date"],
                        "models": [
                            {
                                "model": point["model"],
                                "requests": point.get("requests", 1),
                                "input": point.get("input", 0),
                                "output": point.get("output", 0),
                                "cache_read": point.get("cache_read", 0),
                                "cache_write": point.get("cache_write", 0),
                                "tokens": sum(
                                    point.get(field, 0)
                                    for field in ("input", "output", "cache_read", "cache_write")
                                ),
                            }
                        ],
                    }
                    for point in points
                ],
            },
        }

    def test_second_key_rows_join_their_model_family_with_estimated_quota(self):
        snapshot = self.account_snapshot(
            [
                # OpenCode's own key-1 calls (no source header) set the rate: 2 quota/token.
                row("claude-opus-5-5", date="2026-07-29", prompt=90, output=10, quota=200),
                # Another client at a different rate must not move it.
                row("claude-opus-5-5", date="2026-07-29", source="ducc", prompt=100, quota=900),
                # Only a sourced row exists for this model: 3 quota/token.
                row("gpt-6.2-astra", date="2026-07-30", source="iCode", prompt=10, quota=30),
            ]
        )
        fragments = [
            self.key2_fragment("mac-a", [
                {"date": "2026-07-29", "model": "claude-opus-5-5", "requests": 2, "input": 400, "output": 100},
                {"date": "2026-07-20", "model": "claude-opus-5-5", "input": 999},  # outside the window
            ]),
            self.key2_fragment("mac-b", [
                {"date": "2026-07-29", "model": "claude-opus-5-5", "input": 50},
                {"date": "2026-07-30", "model": "gpt-6.2-astra", "input": 10, "cache_read": 10},
                {"date": "2026-07-30", "model": "gemini 4 carbon", "input": 7},
            ]),
            {"machine_id": "mac-c", "daily": []},
        ]

        combined = usage_report.add_key2_usage(snapshot, fragments, timezone="Asia/Shanghai")

        claude_day = combined["claude"]["daily_timeline"][0]
        self.assertEqual(claude_day["tokens"], 100 + 100 + 550)
        self.assertEqual(claude_day["requests"], 2 + 3)
        self.assertEqual(claude_day["quota"], 200 + 900 + 1100)
        model = claude_day["model_breakdowns"][0]
        self.assertEqual(model["key2_tokens"], 550)
        self.assertEqual(model["pricing_provenance"], "oneapi-estimated")
        codex_day = combined["codex"]["daily_timeline"][0]
        self.assertEqual(codex_day["tokens"], 10 + 20)
        self.assertEqual(codex_day["quota"], 30 + 60)
        residual = combined["daily_timeline"][0]
        self.assertEqual(residual["tokens"], 7)
        self.assertEqual(residual["quota"], 0)
        self.assertEqual(combined["captured_at"], snapshot["captured_at"])
        self.assertEqual(combined["rows"], snapshot["rows"])
        self.assertEqual(
            combined["key2"],
            {
                "source": "opencode-key-ledger",
                "machines": ["mac-a", "mac-b"],
                "window": {"start": "2026-07-27", "end": "2026-07-31"},
                "requests": 5,
                "total_tokens": 550 + 20 + 7,
                "estimated_quota": 1100 + 60,
                "estimated_cost_cny": oneapi_usage.quota_to_cny(1160),
                "estimated_cost_usd": oneapi_usage.quota_to_usd(1160),
                "unpriced_models": ["gemini 4 carbon"],
            },
        )

    def test_external_keys_use_observed_model_names_for_grouping_and_rates(self):
        for gateway, local in (
            ("gemini-4-neon", "Gemini 4 Neon"),
            ("kimi-k3.1-pro", "Kimi K3.1 Pro"),
            ("future-12.5-flash", "Ｆuture_12.5  Flash"),
            ("gpt-12-sample", "GPT 12 Sample"),
        ):
            with self.subTest(gateway=gateway):
                snapshot = self.account_snapshot([row(gateway, prompt=10, quota=30)])
                fragment = self.key2_fragment("mac-a", [
                    {"date": "2026-07-29", "model": local, "input": 20, "cache_read": 10},
                ])
                merged = usage_report.add_key2_usage(
                    snapshot, [fragment], timezone="Asia/Shanghai",
                )
                self.assertEqual(merged["key2"]["unpriced_models"], [])
                owner = merged["codex"] if gateway.startswith("gpt-") else merged
                point, = owner["daily_timeline"]
                model, = point["model_breakdowns"]
                self.assertEqual(model["model"], gateway)
                self.assertCountEqual(model["raw_models"], [local, gateway])
                self.assertEqual((model["total_tokens"], model["quota_total"]), (40, 120))
                self.assertEqual(model["pricing_provenance"], "oneapi-estimated")
                self.assertEqual(merged["raw_totals"]["total_tokens"], 40)

    def test_rolling_window_keeps_the_id_and_estimate_for_unchanged_external_usage(self):
        prior = self.account_snapshot([row("acme-7-pro", date="2026-07-27", prompt=10, quota=30)])
        fragments = [self.key2_fragment("mac", [
            {"date": "2026-07-29", "model": "Acme 7 Pro", "input": 50},
        ])]
        prior = usage_report.add_key2_usage(prior, fragments, timezone="Asia/Shanghai")
        current = self.account_snapshot([])
        current["window"]["start"] = "2026-07-28"
        fragments.append(self.key2_fragment("mac-b", [
            {"date": "2026-07-30", "model": "Acme 7 Pro", "input": 50},
        ]))
        merged = usage_report.add_key2_usage(
            current, fragments, timezone="Asia/Shanghai", prior=prior,
        )
        earlier, later = [day["model_breakdowns"][0] for day in merged["daily_timeline"]]
        self.assertEqual(earlier["model"], "acme-7-pro")
        self.assertEqual(earlier["quota_total"], 150)
        self.assertEqual(later["model"], "acme-7-pro")
        self.assertEqual(later["pricing_provenance"], "unpriced")
        self.assertEqual(later["quota_total"], 0)
        self.assertEqual(oneapi_usage.classify_model("Claude Future 8"), "claude")
        self.assertEqual(oneapi_usage.classify_model("GPT 8 Future"), "codex")

    def test_unknown_ambiguous_and_distinct_versions_are_never_guessed(self):
        account = [
            row("beta-1-pro", prompt=10, quota=20),
            row("beta_1_pro", prompt=10, quota=80),
            row("other-3.1", prompt=1, quota=10),
        ]
        unknown = ["Beta 1 Pro", "New Model", "Other 3 1", "Other 3.1 internal"]
        external, unpriced = oneapi_usage.price_key2_rows(
            account, {"2026-07-29": {
                name: {"input": 10, "requests": 1} for name in [*unknown, "beta-1-pro"]
            }},
        )
        self.assertCountEqual(unpriced, unknown)
        result = oneapi_usage.aggregate_rows([*account, *external])
        models = {m["model"]: m for m in result["daily_timeline"][0]["model_breakdowns"]}
        self.assertEqual(models["beta-1-pro"]["quota_total"], 40)
        self.assertEqual(models["beta_1_pro"]["quota_total"], 80)
        for name in unknown:
            self.assertEqual(models[name.lower()]["pricing_provenance"], "unpriced")
            self.assertEqual(models[name.lower()]["total_tokens"], 10)

    def test_key2_summary_is_published_with_the_oneapi_payload(self):
        public = usage_report.public_oneapi_payload(
            {"key2": {"total_tokens": 1}, "rows": [row("grok-4.5", prompt=1)], "session_health": {}}
        )
        self.assertEqual(public, {"key2": {"total_tokens": 1}})

    def test_unavailable_collection_preserves_prior_oneapi_history(self):
        current = [usage_report.empty_daily_row("2026-07-29")]
        prior = [self.prior_row("2026-07-28", 120, 0.12)]

        rows = usage_report.reconcile_oneapi_rows(
            current,
            prior,
            {"available": False, "complete": False, "note": "session expired"},
        )

        by_date = {row["date"]: row for row in rows}
        self.assertEqual(by_date["2026-07-28"]["oneapi_tokens"], 120)
        self.assertAlmostEqual(by_date["2026-07-28"]["oneapi_cost"], 0.12)

    def test_complete_window_replaces_prior_values_and_keeps_older_history(self):
        current = [usage_report.empty_daily_row("2026-07-29")]
        prior = [
            self.prior_row("2026-07-20", 20, 0.02),
            self.prior_row("2026-07-29", 999, 9.99),
        ]
        fresh = {
            "available": True,
            "complete": True,
            "window": {"start": "2026-07-25", "end": "2026-07-29"},
            "daily_timeline": [
                {
                    "date": "2026-07-29",
                    "tokens": 300,
                    "input": 100,
                    "output": 50,
                    "cache_read": 150,
                    "cache_write": 0,
                    "requests": 2,
                    "cost_usd": 0.14,
                }
            ],
        }

        rows = usage_report.reconcile_oneapi_rows(current, prior, fresh)

        by_date = {row["date"]: row for row in rows}
        self.assertEqual(by_date["2026-07-20"]["oneapi_tokens"], 20)
        self.assertEqual(by_date["2026-07-29"]["oneapi_tokens"], 300)
        self.assertEqual(by_date["2026-07-29"]["oneapi_cache_read"], 150)
        self.assertAlmostEqual(by_date["2026-07-29"]["oneapi_cost"], 0.14)
        self.assertAlmostEqual(by_date["2026-07-29"]["total_cost"], 0.14)

    def test_codex_gateway_series_appends_onto_local_codex(self):
        row = usage_report.empty_daily_row("2026-07-29")
        row.update(
            {
                "codex_tokens": 100,
                "codex_cost": 1.0,
                "codex_input": 50,
                "codex_cache_read": 30,
                "codex_output": 20,
                "codex_models": [{"model": "local-codex", "tokens": 100, "cost": 1.0}],
            }
        )
        codex_data = {
            "daily_timeline": [
                {
                    "date": "2026-07-29",
                    "tokens": 15,
                    "input": 10,
                    "output": 0,
                    "cache_read": 5,
                    "cost_usd": 0.01,
                    "model_breakdowns": [
                        {"model": "gpt-5.6-sol", "total_tokens": 15, "cost_usd": 0.01}
                    ],
                }
            ]
        }

        rows = usage_report.reconcile_codex_rows([row], codex_data)
        merged = rows[0]

        self.assertEqual(merged["codex_tokens"], 115)
        self.assertAlmostEqual(merged["codex_cost"], 1.01)
        self.assertEqual(merged["codex_input"], 60)
        self.assertEqual(merged["codex_cache_read"], 35)
        self.assertEqual(merged["codex_output"], 20)
        self.assertEqual(merged["total_tokens"], 115)
        self.assertEqual(
            {m["model"] for m in merged["codex_models"]},
            {"local-codex", "gpt-5.6-sol"},
        )
        self.assertEqual(merged.get("codex_pricing_version", ""), "")

    def test_codex_gateway_point_on_empty_date_sets_oneapi_provenance(self):
        row = usage_report.empty_daily_row("2026-07-29")
        codex_data = {
            "daily_timeline": [
                {
                    "date": "2026-07-29",
                    "tokens": 15,
                    "input": 10,
                    "output": 0,
                    "cache_read": 5,
                    "cost_usd": 0.01,
                    "model_breakdowns": [
                        {"model": "gpt-5.6-sol", "total_tokens": 15, "cost_usd": 0.01}
                    ],
                }
            ]
        }

        rows = usage_report.reconcile_codex_rows([row], codex_data)
        merged = rows[0]

        self.assertEqual(merged["codex_tokens"], 15)
        self.assertEqual(merged["codex_pricing_provenance"], "oneapi")
        self.assertEqual(merged["codex_pricing_version"], "oneapi")

    def test_codex_payload_merge_keeps_prior_days_outside_fresh_window(self):
        prior = {
            "accounting_version": oneapi_usage.ACCOUNTING_VERSION,
            "daily_timeline": [],
            "codex": {
                "daily_timeline": [
                    {
                        "date": "2026-07-27",
                        "tokens": 3,
                        "input": 3,
                        "output": 0,
                        "cache_read": 0,
                        "cost_usd": 0.001,
                    }
                ]
            },
        }
        fetched = {
            "available": True,
            "complete": True,
            "accounting_version": oneapi_usage.ACCOUNTING_VERSION,
            "window": {"start": "2026-07-28", "end": "2026-07-29"},
            "daily_timeline": [],
            "codex": {
                "daily_timeline": [
                    {
                        "date": "2026-07-29",
                        "tokens": 7,
                        "input": 7,
                        "output": 0,
                        "cache_read": 0,
                        "cost_usd": 0.002,
                    }
                ]
            },
        }

        result = usage_report.reconcile_oneapi_payload(
            prior, fetched, {"daily_timeline": [], "total_tokens": 0}
        )
        codex_days = [p["date"] for p in result["codex"]["daily_timeline"]]
        self.assertEqual(codex_days, ["2026-07-27", "2026-07-29"])

    def test_claude_payload_merge_keeps_prior_days_outside_fresh_window(self):
        def point(date_key: str, tokens: int) -> dict:
            return {
                "date": date_key,
                "tokens": tokens,
                "input": tokens,
                "model_breakdowns": [
                    {
                        "model": "claude-opus-5-5",
                        "input_tokens": tokens,
                        "total_tokens": tokens,
                    }
                ],
            }

        prior = {
            "accounting_version": oneapi_usage.ACCOUNTING_VERSION,
            "daily_timeline": [],
            "claude": {"daily_timeline": [point("2026-07-20", 5), point("2026-07-28", 9)]},
        }
        fetched = {
            "available": True,
            "complete": True,
            "accounting_version": oneapi_usage.ACCOUNTING_VERSION,
            "window": {"start": "2026-07-28", "end": "2026-07-29"},
            "daily_timeline": [],
            "claude": {
                "history": {"first": "2026-07-29", "last": "2026-07-29"},
                "daily_timeline": [point("2026-07-29", 7)],
            },
        }

        result = usage_report.reconcile_oneapi_payload(
            prior, fetched, {"daily_timeline": [], "total_tokens": 0}
        )

        claude = result["claude"]
        # The fresh window replaces its own days, including one with no usage left.
        self.assertEqual(
            [p["date"] for p in claude["daily_timeline"]],
            ["2026-07-20", "2026-07-29"],
        )
        self.assertEqual(claude["history"], {"first": "2026-07-20", "last": "2026-07-29"})
        self.assertEqual(
            claude["daily_timeline"][0]["model_breakdowns"][0]["model"],
            "claude-opus-5-5",
        )

    def test_payload_keeps_prior_models_and_adds_non_overlapping_comate_history(self):
        prior = {
            "accounting_version": oneapi_usage.ACCOUNTING_VERSION,
            "daily_timeline": [
                {
                    "date": "2026-07-20",
                    "tokens": 20,
                    "input": 20,
                    "cost_usd": 0.02,
                    "source": "oneapi",
                    "model_breakdowns": [
                        {"model": "grok-old", "total_tokens": 20, "cost_usd": 0.02}
                    ],
                }
            ],
        }
        fetched = {
            "available": True,
            "complete": True,
            "accounting_version": oneapi_usage.ACCOUNTING_VERSION,
            "window": {"start": "2026-07-25", "end": "2026-07-29"},
            "daily_timeline": [
                {
                    "date": "2026-07-29",
                    "tokens": 30,
                    "input": 30,
                    "cost_usd": 0.03,
                    "model_breakdowns": [
                        {"model": "deepseek-new", "total_tokens": 30, "cost_usd": 0.03}
                    ],
                }
            ],
        }
        comate = {
            "history": {"first": "2026-07-13", "last": "2026-07-29"},
            "total_tokens": 109,
            "daily_timeline": [
                {
                    "date": "2026-07-13",
                    "tokens": 9,
                    "input": 9,
                    "model_breakdowns": [
                        {"model": "GLM-5", "total_tokens": 9, "cost_usd": 0}
                    ],
                },
                {
                    "date": "2026-07-29",
                    "tokens": 100,
                    "input": 100,
                    "model_breakdowns": [
                        {"model": "duplicate-local", "total_tokens": 100, "cost_usd": 0}
                    ],
                },
            ],
        }

        result = usage_report.reconcile_oneapi_payload(prior, fetched, comate)

        by_date = {point["date"]: point for point in result["daily_timeline"]}
        self.assertEqual(set(by_date), {"2026-07-13", "2026-07-20", "2026-07-29"})
        self.assertEqual(by_date["2026-07-13"]["source"], "comate-local")
        self.assertEqual(by_date["2026-07-20"]["model_breakdowns"][0]["model"], "grok-old")
        self.assertEqual(
            by_date["2026-07-29"]["model_breakdowns"][0]["model"],
            "deepseek-new",
        )
        self.assertEqual(result["totals"]["total_tokens"], 59)

    def test_model_over_attribution_is_rejected_instead_of_scaled(self):
        with self.assertRaisesRegex(ValueError, "exceed"):
            usage_report.models_with_remainder(
                [
                    {"model": "a", "tokens": 80, "cost": 8},
                    {"model": "b", "tokens": 40, "cost": 4},
                ],
                total_tokens=90,
                total_cost=9,
            )

    def test_positive_model_remainder_is_labeled_legacy_unknown(self):
        models = usage_report.models_with_remainder(
            [{"model": "known", "tokens": 80, "cost": 8}],
            total_tokens=90,
            total_cost=9,
        )

        self.assertEqual(sum(model["tokens"] for model in models), 90)
        self.assertAlmostEqual(sum(model["cost"] for model in models), 9)
        legacy = next(model for model in models if model["model"] == "Legacy unknown")
        self.assertEqual(legacy["tokens"], 10)
        self.assertAlmostEqual(legacy["cost"], 1.0)


class ListPriceTests(unittest.TestCase):
    def test_gateway_and_local_model_names_resolve_to_list_prices(self):
        for name, canonical in (
            ("claude-opus-5-5", "claude-opus-5-5"),
            ("claude-sonnet-5.5", "claude-sonnet-5-5"),
            ("claude-haiku-5.5", "claude-haiku-5-5"),
            ("claude-opus-4-8", "claude-opus-5"),
            ("gpt-6.1-sol", "gpt-6.1-sol"),
            ("gpt-6-astra", "gpt-6-astra"),
            ("gpt-5.6-sol", "gpt-5.6-sol"),
            ("codex-auto-review", "gpt-5.5"),
        ):
            with self.subTest(name=name):
                self.assertEqual(
                    usage_report.PINNED_PRICE_INDEX[name]["canonical_model"],
                    canonical,
                )

    def test_codex_and_claude_days_are_priced_from_model_tokens(self):
        row = usage_report.empty_daily_row("2026-11-18")
        row.update(
            {
                "codex_tokens": 1_200_000,
                "codex_cost": 0.5,
                "codex_input": 100_000,
                "codex_cache_read": 1_000_000,
                "codex_output": 100_000,
                "codex_models": [
                    # A Mac's rollout row and the gateway row of the same model.
                    {
                        "model": "gpt-6.1-sol",
                        "tokens": 1_100_000,
                        "cost": 0.0,
                        "components_complete": True,
                        "input": 100_000,
                        "output": 0,
                        "cache_read": 1_000_000,
                        "cache_create": 0,
                    },
                    {
                        "model": "gpt-6.1-sol",
                        "total_tokens": 100_000,
                        "cost_usd": 0.5,
                        "input_tokens": 0,
                        "output_tokens": 100_000,
                        "cache_read_tokens": 0,
                        "cache_write_tokens": 0,
                    },
                ],
                "claude_tokens": 1_010_000,
                "claude_cost": 0.4,
                "claude_input": 1_000_000,
                "claude_output": 10_000,
                "claude_models": [
                    {
                        "model": "claude-opus-5-5",
                        "total_tokens": 1_010_000,
                        "cost_usd": 0.4,
                        "input_tokens": 1_000_000,
                        "output_tokens": 10_000,
                        "cache_read_tokens": 0,
                        "cache_write_tokens": 0,
                    }
                ],
                "oneapi_tokens": 10,
                "oneapi_input": 10,
                "oneapi_cost": 0.01,
            }
        )

        usage_report.apply_list_prices([row])

        # gpt-6.1-sol per 1M tokens: $2 input, $0.10 cache read, $10 output.
        self.assertAlmostEqual(row["codex_cost"], 0.2 + 0.1 + 1.0)
        # claude-opus-5-5 per 1M tokens: $4 input, $20 output.
        self.assertAlmostEqual(row["claude_cost"], 4.0 + 0.2)
        # One API keeps the gateway's actual charge.
        self.assertAlmostEqual(row["oneapi_cost"], 0.01)
        self.assertAlmostEqual(row["total_cost"], 1.3 + 4.2 + 0.01)
        [codex_model] = row["codex_models"]
        self.assertEqual(codex_model["tokens"], 1_200_000)
        self.assertEqual(codex_model["pricing_provenance"], "pinned-ledger")
        self.assertEqual(row["codex_pricing_provenance"], "pinned-ledger")
        self.assertTrue(row["claude_pricing_complete"])
        self.assertEqual(row["claude_pricing_version"], usage_report.PRICING_VERSION)

    def test_legacy_residual_is_dropped_only_when_every_model_is_priced(self):
        def codex_row(models: list[dict], cost: float) -> dict:
            row = usage_report.empty_daily_row("2026-07-01")
            tokens = sum(model["tokens"] for model in models)
            row.update(
                {
                    "codex_tokens": tokens,
                    "codex_input": tokens,
                    "codex_cost": cost,
                    "codex_models": models,
                }
            )
            return row

        def model(name: str, tokens: int, cost: float) -> dict:
            return {
                "model": name,
                "tokens": tokens,
                "cost": cost,
                "components_complete": True,
                "input": tokens,
                "output": 0,
                "cache_read": 0,
                "cache_create": 0,
            }

        residual = {"model": "Legacy collector residual", "tokens": 0, "cost": 5.0}
        priced = codex_row([model("gpt-5.6-sol", 1_000_000, 1.0), dict(residual)], 6.0)
        mixed = codex_row(
            [
                model("gpt-5.6-sol", 1_000_000, 1.0),
                model("gpt-5.3-codex-spark", 1_000, 0.0),
                dict(residual),
            ],
            6.0,
        )

        usage_report.apply_list_prices([priced, mixed])

        # gpt-5.6-sol is priced at its regular $5 per 1M input tokens.
        self.assertAlmostEqual(priced["codex_cost"], 5.0)
        self.assertNotIn(
            "Legacy collector residual", {item["model"] for item in priced["codex_models"]}
        )
        self.assertTrue(priced["codex_pricing_complete"])
        self.assertAlmostEqual(mixed["codex_cost"], 5.0 + 5.0)
        self.assertIn(
            "Legacy collector residual", {item["model"] for item in mixed["codex_models"]}
        )
        self.assertFalse(mixed["codex_pricing_complete"])
        self.assertEqual(mixed["codex_pricing_provenance"], "mixed-legacy")

    def test_cost_note_states_the_gateways_actual_charge_for_the_window(self):
        note = usage_report.gateway_charge_note(
            {
                "window": {"start": "2026-11-01", "end": "2026-11-02"},
                "daily_timeline": [
                    {"date": "2026-11-02", "quota": 250_000},
                    {"date": "2026-10-31", "quota": 9_999_999},
                ],
                "claude": {"daily_timeline": [{"date": "2026-11-01", "quota": 2_500_000}]},
                "codex": {"daily_timeline": [{"date": "2026-11-02", "quota": 500_000}]},
            }
        )

        self.assertIn("¥13 for 2026-11-01 to 2026-11-02", note)
        self.assertIn("Claude ¥10, Codex ¥2, other models ¥1", note)

    def test_days_without_model_tokens_keep_their_recorded_cost(self):
        legacy = usage_report.empty_daily_row("2026-09-01")
        legacy.update({"claude_tokens": 1_000, "claude_input": 1_000, "claude_cost": 2.5})
        partial = usage_report.empty_daily_row("2026-09-02")
        partial.update(
            {
                "claude_tokens": 2_000,
                "claude_input": 2_000,
                "claude_cost": 3.0,
                "claude_models": [
                    {
                        "model": "claude-opus-5-5",
                        "tokens": 1_000,
                        "cost": 1.0,
                        "input": 1_000,
                        "output": 0,
                    }
                ],
            }
        )

        usage_report.apply_list_prices([legacy, partial])

        self.assertAlmostEqual(legacy["claude_cost"], 2.5)
        self.assertNotIn("claude_pricing_version", legacy)
        # The unattributed 1,000 tokens keep their $2.00; the priced model is repriced.
        self.assertAlmostEqual(partial["claude_cost"], 1_000 * 4e-6 + 2.0)
        self.assertFalse(partial["claude_pricing_complete"])
        self.assertEqual(partial["claude_pricing_provenance"], "mixed-legacy")


class SourceStatusTests(unittest.TestCase):
    def test_public_oneapi_status_preserves_actionable_failure_codes(self):
        for error_code in (
            "oneapi_reauth_required",
            "oneapi_account_mismatch",
            "oneapi_browser_unavailable",
            "oneapi_network_unavailable",
        ):
            with self.subTest(error_code=error_code):
                self.assertEqual(
                    usage_report.public_source_error("oneapi", error_code),
                    error_code,
                )

    def test_merge_does_not_retry_oneapi_after_publish_collection_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            machines = root / "machines"
            machines.mkdir()
            (machines / "mac-test.json").write_text(
                json.dumps(
                    {
                        "machine_id": "mac-test",
                        "hostname": "mac-test.local",
                        "timezone": "Asia/Shanghai",
                        "daily": [],
                    }
                ),
                encoding="utf-8",
            )
            usage_path = root / "usage.json"
            usage_path.write_text(
                json.dumps(
                    {
                        "timezone": "Asia/Shanghai",
                        "cursor_pricing_version": usage_report.CURSOR_PRICING_VERSION,
                        "daily": [],
                    }
                ),
                encoding="utf-8",
            )
            status_path = root / "oneapi-status.json"
            status_path.write_text(
                json.dumps({"error_code": "oneapi_reauth_required"}),
                encoding="utf-8",
            )

            with (
                mock.patch.object(
                    usage_report,
                    "local_today",
                    return_value="2026-07-31",
                ),
                mock.patch.object(
                    usage_report,
                    "fetch_cursor_usage",
                    return_value={
                        "available": False,
                        "complete": False,
                        "error": "missing local Cursor access token",
                    },
                ),
                mock.patch.object(
                    usage_report.oneapi_usage,
                    "collect_oneapi",
                ) as collect_oneapi,
                mock.patch.dict(
                    usage_report.os.environ,
                    {
                        "ONEAPI_STATUS_PATH": str(status_path),
                    },
                    clear=False,
                ),
            ):
                result = usage_report.collect_usage(
                    root,
                    "Asia/Shanghai",
                    500,
                    machine_id="mac-test",
                    machines_dir=machines,
                    merge_only=True,
                    usage_json_path=usage_path,
                    skip_oneapi_live=True,
                )

        collect_oneapi.assert_not_called()
        self.assertEqual(
            result["source_status"]["oneapi"]["error"],
            "oneapi_reauth_required",
        )

    def test_reconciles_all_sources_and_preserves_last_success_when_stale(self):
        attempted_at = "2026-07-30T12:00:00+08:00"
        prior = {
            "source_status": {
                "oneapi": {
                    "status": "fresh",
                    "attempted_at": "2026-07-29T12:00:00+08:00",
                    "last_success_at": "2026-07-29T12:00:00+08:00",
                    "window_end": "2026-07-29",
                    "lag_days": 0,
                    "error": "",
                }
            }
        }
        attempts = {
            "codex": {
                "attempted": True,
                "fresh": True,
                "has_data": True,
                "window_end": "2026-07-30",
                "error": "",
            },
            "claude": {
                "attempted": True,
                "fresh": True,
                "has_data": False,
                "window_end": "2026-07-30",
                "error": "",
            },
            "cursor": {
                "attempted": True,
                "fresh": False,
                "has_data": False,
                "window_end": "",
                "error": "missing local Cursor access token",
            },
            "oneapi": {
                "attempted": True,
                "fresh": False,
                "has_data": True,
                "window_end": "",
                "error": "session expired",
            },
        }

        result = usage_report.reconcile_source_status(
            prior,
            attempts,
            attempted_at=attempted_at,
            today="2026-07-30",
        )

        self.assertEqual(set(result), {"codex", "claude", "cursor", "oneapi"})
        self.assertEqual(
            result["codex"],
            {
                "status": "fresh",
                "attempted_at": attempted_at,
                "last_success_at": attempted_at,
                "window_end": "2026-07-30",
                "lag_days": 0,
                "error": "",
            },
        )
        self.assertEqual(result["claude"]["status"], "fresh")
        self.assertEqual(result["cursor"]["status"], "failed")
        self.assertIsNone(result["cursor"]["lag_days"])
        self.assertEqual(result["oneapi"]["status"], "stale")
        self.assertEqual(
            result["oneapi"]["last_success_at"],
            "2026-07-29T12:00:00+08:00",
        )
        self.assertEqual(result["oneapi"]["window_end"], "2026-07-29")
        self.assertEqual(result["oneapi"]["lag_days"], 1)
        self.assertEqual(result["oneapi"]["error"], "oneapi_unavailable")

    def test_oneapi_failure_keeps_prior_stats_and_marks_source_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            machines = root / "machines"
            machines.mkdir()
            usage_path = root / "usage.json"

            (machines / "mac-test.json").write_text(
                json.dumps(
                    {
                        "machine_id": "mac-test",
                        "hostname": "mac-test.local",
                        "timezone": "Asia/Shanghai",
                        "daily": [],
                    }
                ),
                encoding="utf-8",
            )
            prior_row = usage_report.empty_daily_row("2026-07-29")
            prior_row.update(
                {
                    "oneapi_tokens": 120,
                    "oneapi_input": 100,
                    "oneapi_output": 20,
                    "oneapi_requests": 2,
                    "oneapi_cost": 0.14,
                }
            )
            prior_oneapi = {
                "available": True,
                "complete": True,
                "accounting_version": oneapi_usage.ACCOUNTING_VERSION,
                "request_count": 2,
                "pages": 7,
                "window": {"start": "2026-07-25", "end": "2026-07-29"},
                "history": {"first": "2026-07-29", "last": "2026-07-29"},
                "totals": {
                    "input_tokens": 100,
                    "output_tokens": 20,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "total_tokens": 120,
                    "quota": 250_000,
                    "cost_cny": 1.0,
                    "cost_usd": 0.14,
                    "requests": 2,
                },
                "daily_timeline": [
                    {
                        "date": "2026-07-29",
                        "tokens": 120,
                        "input": 100,
                        "output": 20,
                        "cache_read": 0,
                        "cache_write": 0,
                        "requests": 2,
                        "quota": 250_000,
                        "cost_cny": 1.0,
                        "cost_usd": 0.14,
                        "source": "oneapi",
                        "model_breakdowns": [],
                    }
                ],
            }
            prior_payload = {
                "generated_at": "2026-07-29T12:00:00+08:00",
                "timezone": "Asia/Shanghai",
                "cursor_mutable_from": "2026-07-29",
                "source_status": {
                    "oneapi": {
                        "status": "fresh",
                        "attempted_at": "2026-07-29T12:00:00+08:00",
                        "last_success_at": "2026-07-29T12:00:00+08:00",
                        "window_end": "2026-07-29",
                        "lag_days": 0,
                        "error": "",
                    }
                },
                "oneapi": prior_oneapi,
                "daily": [prior_row],
            }
            usage_path.write_text(json.dumps(prior_payload), encoding="utf-8")

            with (
                mock.patch.object(
                    usage_report,
                    "local_today",
                    return_value="2026-07-30",
                ),
                mock.patch.object(
                    usage_report,
                    "fetch_cursor_usage",
                    return_value={
                        "available": False,
                        "complete": False,
                        "error": "missing local Cursor access token",
                    },
                ),
                mock.patch.object(
                    usage_report.oneapi_usage,
                    "collect_oneapi",
                    side_effect=usage_report.oneapi_usage.OneApiBrowserUnavailable("Chrome unavailable"),
                ),
            ):
                result = usage_report.collect_usage(
                    root,
                    "Asia/Shanghai",
                    500,
                    machine_id="mac-test",
                    machines_dir=machines,
                    merge_only=True,
                    usage_json_path=usage_path,
                )

        self.assertEqual(result["oneapi"]["request_count"], 2)
        self.assertEqual(result["oneapi"]["pages"], 7)
        self.assertEqual(result["oneapi"]["totals"], prior_oneapi["totals"])
        self.assertEqual(
            result["daily_timeline_rows"][0]["oneapi_tokens"],
            120,
        )
        status = result["source_status"]["oneapi"]
        self.assertEqual(status["status"], "stale")
        self.assertEqual(
            status["last_success_at"],
            "2026-07-29T12:00:00+08:00",
        )
        self.assertEqual(status["window_end"], "2026-07-29")
        self.assertEqual(status["lag_days"], 1)
        self.assertEqual(status["error"], "oneapi_browser_unavailable")

    def test_repeated_oneapi_failure_without_data_remains_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            machines = root / "machines"
            machines.mkdir()
            usage_path = root / "usage.json"
            (machines / "mac-test.json").write_text(
                json.dumps(
                    {
                        "machine_id": "mac-test",
                        "hostname": "mac-test.local",
                        "timezone": "Asia/Shanghai",
                        "collected_at": "2026-07-30T08:15:00+08:00",
                        "daily": [],
                    }
                ),
                encoding="utf-8",
            )
            usage_path.write_text(
                json.dumps(
                    {
                        "timezone": "Asia/Shanghai",
                        "cursor_mutable_from": "2026-07-29",
                        "source_status": {
                            "oneapi": {
                                "status": "failed",
                                "attempted_at": "2026-07-29T12:00:00+08:00",
                                "last_success_at": "",
                                "window_end": "",
                                "lag_days": None,
                                "error": "previous failure",
                            }
                        },
                        "oneapi": {
                            "accounting_version": oneapi_usage.ACCOUNTING_VERSION,
                            "daily_timeline": [],
                        },
                        "daily": [],
                    }
                ),
                encoding="utf-8",
            )

            with (
                mock.patch.object(
                    usage_report,
                    "local_today",
                    return_value="2026-07-30",
                ),
                mock.patch.object(
                    usage_report,
                    "fetch_cursor_usage",
                    return_value={
                        "available": False,
                        "complete": False,
                        "error": "missing local Cursor access token",
                    },
                ),
                mock.patch.object(
                    usage_report.oneapi_usage,
                    "collect_oneapi",
                    side_effect=usage_report.oneapi_usage.OneApiBrowserUnavailable("Chrome unavailable"),
                ),
            ):
                result = usage_report.collect_usage(
                    root,
                    "Asia/Shanghai",
                    500,
                    machine_id="mac-test",
                    machines_dir=machines,
                    merge_only=True,
                    usage_json_path=usage_path,
                )

        status = result["source_status"]["oneapi"]
        self.assertEqual(status["status"], "failed")
        self.assertEqual(status["last_success_at"], "")
        self.assertEqual(status["window_end"], "")
        self.assertIsNone(status["lag_days"])
        self.assertEqual(status["error"], "oneapi_browser_unavailable")

    def test_collect_usage_redacts_source_errors_but_logs_raw_diagnostics(self):
        sentinel = "SENTINEL_SECRET_TOKEN"
        cursor_path = f"/Users/private/{sentinel}/cursor-state.json"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            machines = root / "machines"
            machines.mkdir()
            usage_path = root / "usage.json"
            (machines / "mac-test.json").write_text(
                json.dumps(
                    {
                        "machine_id": "mac-test",
                        "hostname": "mac-test.local",
                        "timezone": "Asia/Shanghai",
                        "collected_at": "2026-07-30T08:15:00+08:00",
                        "daily": [],
                    }
                ),
                encoding="utf-8",
            )
            usage_path.write_text(
                json.dumps(
                    {
                        "timezone": "Asia/Shanghai",
                        "cursor_mutable_from": "2026-07-29",
                        "oneapi": {
                            "accounting_version": oneapi_usage.ACCOUNTING_VERSION,
                            "daily_timeline": [],
                        },
                        "daily": [],
                    }
                ),
                encoding="utf-8",
            )
            stderr = io.StringIO()

            with (
                mock.patch.object(
                    usage_report,
                    "local_today",
                    return_value="2026-07-30",
                ),
                mock.patch.object(
                    usage_report,
                    "fetch_cursor_usage",
                    return_value={
                        "available": False,
                        "complete": False,
                        "error": (
                            f"authentication failed token={sentinel} "
                            f"state={cursor_path}"
                        ),
                    },
                ),
                mock.patch.object(
                    usage_report.oneapi_usage,
                    "collect_oneapi",
                    side_effect=usage_report.oneapi_usage.OneApiBrowserUnavailable("Chrome unavailable"),
                ),
                mock.patch.object(usage_report.sys, "stderr", stderr),
            ):
                result = usage_report.collect_usage(
                    root,
                    "Asia/Shanghai",
                    500,
                    machine_id="mac-test",
                    machines_dir=machines,
                    merge_only=True,
                    usage_json_path=usage_path,
                )

        serialized_status = json.dumps(result["source_status"])
        self.assertNotIn(sentinel, serialized_status)
        self.assertNotIn(cursor_path, serialized_status)
        self.assertEqual(
            result["source_status"]["cursor"]["error"],
            "cursor_unavailable",
        )
        self.assertEqual(
            result["source_status"]["oneapi"]["error"],
            "oneapi_browser_unavailable",
        )
        self.assertIn(sentinel, stderr.getvalue())
        self.assertIn(cursor_path, stderr.getvalue())

    def test_merge_only_derives_fresh_local_status_from_current_fragment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            machines = root / "machines"
            machines.mkdir()
            usage_path = root / "usage.json"
            collected_at = "2026-07-30T08:15:00+08:00"
            (machines / "mac-test.json").write_text(
                json.dumps(
                    {
                        "machine_id": "mac-test",
                        "hostname": "mac-test.local",
                        "timezone": "Asia/Shanghai",
                        "collected_at": collected_at,
                        "daily": [],
                    }
                ),
                encoding="utf-8",
            )
            usage_path.write_text(
                json.dumps(
                    {
                        "timezone": "Asia/Shanghai",
                        "cursor_mutable_from": "2026-07-29",
                        "oneapi": {
                            "accounting_version": oneapi_usage.ACCOUNTING_VERSION,
                            "daily_timeline": [],
                        },
                        "daily": [],
                    }
                ),
                encoding="utf-8",
            )

            with (
                mock.patch.object(
                    usage_report,
                    "local_today",
                    return_value="2026-07-30",
                ),
                mock.patch.object(
                    usage_report,
                    "fetch_cursor_usage",
                    return_value={
                        "available": False,
                        "complete": False,
                        "error": "missing local Cursor access token",
                    },
                ),
                mock.patch.object(
                    usage_report.oneapi_usage,
                    "collect_oneapi",
                    side_effect=usage_report.oneapi_usage.OneApiBrowserUnavailable("Chrome unavailable"),
                ),
            ):
                result = usage_report.collect_usage(
                    root,
                    "Asia/Shanghai",
                    500,
                    machine_id="mac-test",
                    machines_dir=machines,
                    merge_only=True,
                    usage_json_path=usage_path,
                )

        for source in ("codex",):
            status = result["source_status"][source]
            self.assertEqual(status["status"], "fresh")
            self.assertEqual(status["attempted_at"], collected_at)
            self.assertEqual(status["last_success_at"], collected_at)
            self.assertEqual(status["window_end"], "2026-07-30")
            self.assertEqual(status["lag_days"], 0)
            self.assertEqual(status["error"], "")

    def test_local_status_uses_oldest_fragment_across_all_machines(self):
        attempts = usage_report.local_fragment_source_attempt(
            [
                {
                    "machine_id": "mac-fresh",
                    "collected_at": "2026-07-30T08:15:00+08:00",
                },
                {
                    "machine_id": "mac-offline",
                    "collected_at": "2026-07-29T03:35:00+08:00",
                },
            ],
            "Asia/Shanghai",
            "2026-07-30",
            attempted=False,
        )

        result = usage_report.reconcile_source_status(
            {},
            {"codex": attempts, "claude": attempts},
            attempted_at="2026-07-30T12:00:00+08:00",
            today="2026-07-30",
        )

        for source in ("codex", "claude"):
            status = result[source]
            self.assertEqual(status["status"], "stale")
            self.assertEqual(
                status["last_success_at"],
                "2026-07-29T03:35:00+08:00",
            )
            self.assertEqual(status["window_end"], "2026-07-29")
            self.assertEqual(status["lag_days"], 1)

    def test_local_status_ignores_retired_machine_fragments(self):
        attempts = usage_report.local_fragment_source_attempt(
            [
                {
                    "machine_id": "mac-fresh",
                    "collected_at": "2026-07-30T08:15:00+08:00",
                },
                {
                    "machine_id": "mac-retired",
                    "collected_at": "2026-07-01T03:35:00+08:00",
                    "retired": True,
                },
            ],
            "Asia/Shanghai",
            "2026-07-30",
            attempted=False,
        )

        result = usage_report.reconcile_source_status(
            {},
            {"codex": attempts},
            attempted_at="2026-07-30T12:00:00+08:00",
            today="2026-07-30",
        )

        self.assertEqual(result["codex"]["status"], "fresh")
        self.assertEqual(result["codex"]["window_end"], "2026-07-30")
        self.assertEqual(result["codex"]["lag_days"], 0)

    def test_cursor_status_uses_actual_data_through_date(self):
        result = usage_report.reconcile_source_status(
            {},
            {
                "cursor": {
                    "attempted": True,
                    "fresh": True,
                    "has_data": True,
                    "window_end": "2026-08-15",
                    "error": "",
                }
            },
            attempted_at="2026-09-06T20:00:00+08:00",
            today="2026-09-06",
        )

        self.assertEqual(result["cursor"]["status"], "stale")
        self.assertEqual(result["cursor"]["window_end"], "2026-08-15")
        self.assertEqual(result["cursor"]["lag_days"], 22)
        self.assertEqual(result["cursor"]["error"], "cursor_data_lagging")

    def test_retired_machine_metadata_survives_a_future_fragment_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            machines = Path(tmp)
            fragment = machines / "mac-test.json"
            fragment.write_text(
                json.dumps(
                    {
                        "machine_id": "mac-test",
                        "hostname": "mac-test.local",
                        "retired": True,
                        "retired_at": "2026-07-30T12:00:00+08:00",
                        "retirement_note": "historical",
                        "daily": [],
                    }
                ),
                encoding="utf-8",
            )

            usage_report.machine_fragments.write_machine_fragment_append(
                machines,
                "mac-test",
                "Asia/Shanghai",
                [],
                usage_report.TOOL_TOKEN_FIELDS,
                usage_report.safe_int,
                usage_report.safe_float,
                today="2026-07-30",
                hostname="mac-test.local",
            )

            written = json.loads(fragment.read_text(encoding="utf-8"))
            self.assertTrue(written["retired"])
            self.assertEqual(written["retired_at"], "2026-07-30T12:00:00+08:00")
            self.assertEqual(written["retirement_note"], "historical")

    def test_retired_machine_does_not_block_hostname_reuse(self):
        fragments = [
            {
                "machine_id": "mac-retired",
                "hostname": "same-mac.local",
                "retired": True,
                "daily": [],
            },
            {
                "machine_id": "mac-current",
                "hostname": "same-mac.local",
                "daily": [],
            },
        ]

        usage_report.machine_fragments.validate_unique_fragment_hostnames(fragments)

    def test_incomplete_model_scan_does_not_advance_breakdown_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            machines = Path(tmp)
            fragment = machines / "mac-test.json"
            fragment.write_text(
                json.dumps(
                    {
                        "machine_id": "mac-test",
                        "daily": [],
                        "model_breakdown_version": usage_report.MODEL_BREAKDOWN_VERSION - 1,
                    }
                ),
                encoding="utf-8",
            )

            usage_report.persist_local_model_metadata(
                fragment,
                [],
                {},
                model_seed_complete=False,
            )

            written = json.loads(fragment.read_text(encoding="utf-8"))
            self.assertEqual(
                written["model_breakdown_version"],
                usage_report.MODEL_BREAKDOWN_VERSION - 1,
            )

    def test_unpriced_cost_decrease_settles_without_reopening_the_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            machines = Path(tmp)
            fragment = machines / "mac-test.json"
            fragment.write_text(
                json.dumps(
                    {
                        "machine_id": "mac-test",
                        "mutable_from": "2026-09-05",
                        "daily": [
                            {
                                "date": "2026-07-16",
                                "codex_tokens": 100,
                                "codex_cost": 9.0,
                                "codex_input": 20,
                                "codex_cache_read": 70,
                                "codex_output": 10,
                                "codex_reasoning": 4,
                                "codex_models": [
                                    {"model": "gpt-5.6-sol", "tokens": 100, "cost": 9.0}
                                ],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            usage_report.persist_local_model_metadata(
                fragment,
                [
                    {
                        "date": "2026-07-16",
                        "tokens": 100,
                        "cost": 4.0,
                        "input": 20,
                        "cache_read": 70,
                        "output": 10,
                        "reasoning": 4,
                        "snapshot_complete": True,
                        "pricing_complete": False,
                        "pricing_version": usage_report.PRICING_VERSION,
                        "pricing_provenance": "mixed-legacy",
                        "models": [
                            {"model": "gpt-5.6-sol", "tokens": 60, "cost": 4.0},
                            {"model": "unknown", "tokens": 40, "cost": 0.0},
                        ],
                    }
                ],
                {},
                model_seed_complete=True,
            )

            written = json.loads(fragment.read_text(encoding="utf-8"))
            row = written["daily"][0]
            # The newer per-model facts are adopted, the durable cost is kept,
            # and its remainder stays explicit.
            self.assertEqual(row["codex_tokens"], 100)
            self.assertEqual(row["codex_cost"], 9.0)
            self.assertEqual(
                sum(model["tokens"] for model in row["codex_models"]), 100
            )
            self.assertAlmostEqual(
                sum(model["cost"] for model in row["codex_models"]), 9.0
            )
            self.assertFalse(row["codex_pricing_complete"])
            self.assertEqual(row["codex_pricing_provenance"], "legacy-preserved")
            # Settled in place: the durable boundary must not walk backwards.
            self.assertEqual(written["mutable_from"], "2026-09-05")
            self.assertEqual(
                written["last_append_stats"]["pricing_regression_dates"],
                ["2026-07-16"],
            )
            self.assertNotIn(
                "model_reconcile_failure_dates", written["last_append_stats"]
            )

    def test_main_writes_source_status_to_usage_json(self):
        source_status = {
            source: {
                "status": "fresh",
                "attempted_at": "2026-07-30T12:00:00+08:00",
                "last_success_at": "2026-07-30T12:00:00+08:00",
                "window_end": "2026-07-30",
                "lag_days": 0,
                "error": "",
            }
            for source in ("codex", "claude", "cursor", "oneapi")
        }
        collected = {
            "generated_at": "2026-07-30T12:00:00+08:00",
            "timezone": "Asia/Shanghai",
            "cursor_mutable_from": "2026-07-29",
            "cursor_reconciliation": {},
            "machine_id": "mac-test",
            "machines": ["mac-test"],
            "tools": [],
            "timeline_meta": {},
            "oneapi": {},
            "daily_timeline_rows": [],
            "source_status": source_status,
            "fragment_meta": {},
        }

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "usage.json"
            with (
                mock.patch.object(
                    usage_report.sys,
                    "argv",
                    [
                        "usage_pipeline.py",
                        "--json-out",
                        str(output),
                        "--machine-id",
                        "mac-test",
                    ],
                ),
                mock.patch.object(
                    usage_report,
                    "collect_usage",
                    return_value=collected,
                ),
                mock.patch.object(
                    usage_report.machine_fragments,
                    "write_json_atomic",
                ) as write_json,
            ):
                self.assertEqual(usage_report.main(), 0)

        written_payload = write_json.call_args.args[1]
        self.assertEqual(written_payload["source_status"], source_status)

    def test_main_redacts_untrusted_status_and_oneapi_diagnostics(self):
        sentinel = "SENTINEL_PUBLIC_SECRET"
        collected = {
            "generated_at": "2026-07-30T12:00:00+08:00",
            "timezone": "Asia/Shanghai",
            "cursor_mutable_from": "2026-07-29",
            "cursor_reconciliation": {},
            "machine_id": "mac-test",
            "machines": ["mac-test"],
            "tools": [],
            "timeline_meta": {},
            "oneapi": {
                "accounting_version": oneapi_usage.ACCOUNTING_VERSION,
                "totals": {"total_tokens": 120},
                "state_path": f"/Users/private/{sentinel}/state.json",
                "note": f"failed with token={sentinel}",
                "error": f"internal error {sentinel}",
            },
            "daily_timeline_rows": [],
            "source_status": {
                "cursor": {
                    "status": "failed",
                    "attempted_at": "2026-07-30T12:00:00+08:00",
                    "last_success_at": "",
                    "window_end": "",
                    "lag_days": None,
                    "error": f"token={sentinel} /Users/private/state.json",
                },
                "oneapi": {
                    "status": "failed",
                    "attempted_at": "2026-07-30T12:00:00+08:00",
                    "last_success_at": "",
                    "window_end": "",
                    "lag_days": None,
                    "error": f"state=/Users/private/{sentinel}/state.json",
                },
            },
            "fragment_meta": {},
        }

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "usage.json"
            with (
                mock.patch.object(
                    usage_report.sys,
                    "argv",
                    [
                        "usage_pipeline.py",
                        "--json-out",
                        str(output),
                        "--machine-id",
                        "mac-test",
                    ],
                ),
                mock.patch.object(
                    usage_report,
                    "collect_usage",
                    return_value=collected,
                ),
                mock.patch.object(
                    usage_report.machine_fragments,
                    "write_json_atomic",
                ) as write_json,
            ):
                self.assertEqual(usage_report.main(), 0)

        written_payload = write_json.call_args.args[1]
        serialized = json.dumps(written_payload)
        self.assertNotIn(sentinel, serialized)
        self.assertNotIn("/Users/private", serialized)
        self.assertEqual(
            written_payload["source_status"]["cursor"]["error"],
            "cursor_unavailable",
        )
        self.assertEqual(
            written_payload["source_status"]["oneapi"]["error"],
            "oneapi_unavailable",
        )
        self.assertEqual(
            written_payload["oneapi"],
            {
                "accounting_version": oneapi_usage.ACCOUNTING_VERSION,
                "totals": {"total_tokens": 120},
            },
        )


if __name__ == "__main__":
    unittest.main()
