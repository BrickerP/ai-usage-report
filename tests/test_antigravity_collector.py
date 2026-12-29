from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from ledger.sources.antigravity import collect_antigravity_daily, normalize_antigravity_model


def _write_transcript(brain_root: Path, conv_id: str, lines: list[dict | str]) -> Path:
    path = brain_root / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = [
        line if isinstance(line, str) else json.dumps(line)
        for line in lines
    ]
    path.write_text("\n".join(rendered) + "\n", encoding="utf-8")
    return path


class AntigravityCollectorTests(unittest.TestCase):
    def test_normalize_antigravity_model(self) -> None:
        self.assertEqual(normalize_antigravity_model("gemini-4-neon-xhigh"), "gemini-4-neon")
        self.assertEqual(normalize_antigravity_model("gemini-4-carbon-high"), "gemini-4-carbon")
        self.assertEqual(normalize_antigravity_model("gemini-helium-low"), "gemini-helium")
        self.assertEqual(normalize_antigravity_model("models/gemini-4-hydrogen-xhigh"), "gemini-4-hydrogen")
        self.assertEqual(normalize_antigravity_model("gemini-4-hydrogen-tiered-high"), "gemini-4-hydrogen")
        self.assertEqual(normalize_antigravity_model("models/gemini-4-hydrogen-tiered-xhigh"), "gemini-4-hydrogen")
        self.assertEqual(normalize_antigravity_model("gemini-3.7-flash-tiered"), "gemini-3.7-flash")
        self.assertEqual(normalize_antigravity_model("gemini-3.5-flash-extra-low"), "gemini-3.5-flash")
        self.assertEqual(normalize_antigravity_model("claude-opus-5-5-high"), "claude-opus-5-5")
        self.assertEqual(normalize_antigravity_model("claude-opus-5-5-max"), "claude-opus-5-5")
        self.assertEqual(normalize_antigravity_model("claude-sonnet-5-5-max"), "claude-sonnet-5-5")
        self.assertEqual(normalize_antigravity_model("MODEL_PLACEHOLDER_M535"), "gemini-4-neon")
        self.assertEqual(normalize_antigravity_model("models/MODEL_PLACEHOLDER_M528"), "gemini-4-hydrogen")
        self.assertEqual(normalize_antigravity_model("MODEL_PLACEHOLDER_M402"), "claude-opus-5-5")
        # Unknown placeholders remain identifiable for mid-session inheritance or fail-closed audit.
        self.assertEqual(normalize_antigravity_model("MODEL_PLACEHOLDER_M999"), "model_placeholder_m999")
        # Never strip -max from OpenAI codex-max models.
        self.assertEqual(normalize_antigravity_model("gpt-5.1-codex-max"), "gpt-5.1-codex-max")
        self.assertEqual(normalize_antigravity_model(None), "")

    def test_multi_root_collection_checkpoint_inheritance_and_unattributed_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            app_brain = home / ".gemini" / "antigravity" / "brain"
            cli_brain = home / ".gemini" / "antigravity-cli" / "brain"
            ide_brain = home / ".gemini" / "antigravity-ide" / "brain"

            # 1) App session: PLANNER_RESPONSE + CHECKPOINT (model=None) + non-token USER_INPUT
            _write_transcript(
                app_brain,
                "conv-app-1",
                [
                    {"step_index": 0, "source": "USER", "type": "USER_INPUT", "created_at": "2026-12-21T01:00:00Z"},
                    {
                        "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-21T01:00:05Z", "model": "gemini-4-neon-xhigh",
                        "input_tokens": 1000, "output_tokens": 200, "cache_read_tokens": 5000,
                    },
                    {
                        "step_index": 2, "source": "SYSTEM", "type": "CHECKPOINT",
                        "created_at": "2026-12-21T01:05:00Z", "model": None,
                        "input_tokens": 300, "output_tokens": 50, "cache_read_tokens": 2000,
                    },
                ],
            )

            # 2) CLI (agy) session: crosses UTC midnight -> Asia/Shanghai next day + duplicate step_index
            _write_transcript(
                cli_brain,
                "conv-cli-1",
                [
                    {
                        "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-20T16:30:00Z", "model": "gemini-4-carbon-high",
                        "input_tokens": 500, "output_tokens": 100, "cache_read_tokens": 1000,
                    },
                    # Rewritten/updated step_index=1 with higher count supersedes earlier line
                    {
                        "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-20T16:30:00Z", "model": "gemini-4-carbon-high",
                        "input_tokens": 600, "output_tokens": 120, "cache_read_tokens": 1000,
                    },
                ],
            )

            # 3) IDE session: checkpoint before first declared model inherits first_file_model
            _write_transcript(
                ide_brain,
                "conv-ide-1",
                [
                    {
                        "step_index": 0, "source": "SYSTEM", "type": "CHECKPOINT",
                        "created_at": "2026-12-21T03:00:00Z", "model": None,
                        "input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 0,
                    },
                    {
                        "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-21T03:01:00Z", "model": "gemini-helium-medium",
                        "input_tokens": 400, "output_tokens": 80, "cache_read_tokens": 1000,
                        "cache_write_tokens": 250,
                    },
                ],
            )

            # 4) Legacy unattributed session (model=None on every step) -> skipped cleanly
            _write_transcript(
                app_brain,
                "conv-legacy-none",
                [
                    {
                        "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                        "created_at": "2026-11-17T08:00:00Z", "model": None,
                        "input_tokens": 99999, "output_tokens": 8888, "cache_read_tokens": 77777,
                    },
                ],
            )

            result = collect_antigravity_daily(home, "Asia/Shanghai")

        self.assertTrue(result["scan_complete"])
        self.assertEqual(result["scan_errors"], {"unreadable_files": 0, "invalid_json_lines": 0, "invalid_timestamps": 0})
        self.assertEqual(len(result["daily"]), 1)
        day_row = result["daily"][0]
        self.assertEqual(day_row["date"], "2026-12-21")
        by_model = {m["model"]: m for m in day_row["models"]}
        self.assertEqual(set(by_model), {"gemini-4-neon", "gemini-4-carbon", "gemini-helium"})
        # App: 1000+300 input, 200+50 output, 5000+2000 cache_read
        self.assertEqual(by_model["gemini-4-neon"], {"model": "gemini-4-neon", "input": 1300, "output": 250, "cache_read": 7000, "cache_write": 0})
        # CLI: deduped to 600 input, 120 output, 1000 cache_read (2026-12-20T16:30Z == 2026-12-21T00:30+08)
        self.assertEqual(by_model["gemini-4-carbon"], {"model": "gemini-4-carbon", "input": 600, "output": 120, "cache_read": 1000, "cache_write": 0})
        # IDE: 100+400 input, 20+80 output, 1000 cache_read, 250 cache_write
        self.assertEqual(by_model["gemini-helium"], {"model": "gemini-helium", "input": 500, "output": 100, "cache_read": 1000, "cache_write": 250})

    def test_window_filtering_preserves_prior_model_context_and_flags_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            custom_root = Path(tmp) / "custom_brain"
            # Multi-day session: model declared on Dec 19, checkpoint on Dec 21 inside window.
            _write_transcript(
                custom_root,
                "conv-multiday",
                [
                    {
                        "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-19T05:00:00Z", "model": "gemini-4-hydrogen-xhigh",
                        "input_tokens": 100, "output_tokens": 10, "cache_read_tokens": 0,
                    },
                    "{corrupt json line",
                    {
                        "step_index": 2, "source": "SYSTEM", "type": "CHECKPOINT",
                        "created_at": "2026-12-21T05:00:00Z", "model": None,
                        "input_tokens": 200, "output_tokens": 20, "cache_read_tokens": 500,
                    },
                    {
                        "step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE",
                        "created_at": "not-a-timestamp", "model": "gemini-4-hydrogen-xhigh",
                        "input_tokens": 50, "output_tokens": 5, "cache_read_tokens": 0,
                    },
                ],
            )
            _write_transcript(
                custom_root,
                "conv-subagent-tiered",
                [
                    {
                        "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-21T06:00:00Z", "model": "gemini-4-hydrogen-tiered-high",
                        "input_tokens": 300, "output_tokens": 40, "cache_read_tokens": 1000,
                    },
                ],
            )
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_BRAIN_DIRS": str(custom_root)}):
                result = collect_antigravity_daily(
                    Path(tmp),
                    "Asia/Shanghai",
                    since="2026-12-20",
                    until="2026-12-21",
                )

        self.assertFalse(result["scan_complete"])
        self.assertEqual(result["scan_errors"]["invalid_json_lines"], 1)
        self.assertEqual(result["scan_errors"]["invalid_timestamps"], 1)
        self.assertEqual(len(result["daily"]), 1)
        self.assertEqual(result["daily"][0]["date"], "2026-12-21")
        self.assertEqual(
            result["daily"][0]["models"][0],
            {"model": "gemini-4-hydrogen", "input": 500, "output": 60, "cache_read": 1500, "cache_write": 0},
        )

    def test_cross_fork_deduplication_counts_copied_prefix_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_brain = Path(tmp) / ".gemini" / "antigravity" / "brain"
            shared_step_1 = {
                "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-21T08:00:00Z", "model": "gemini-4-neon-xhigh",
                "input_tokens": 1000, "output_tokens": 100, "cache_read_tokens": 50000,
            }
            shared_step_2 = {
                "step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-21T08:01:00Z", "model": "gemini-4-neon-xhigh",
                "input_tokens": 500, "output_tokens": 50, "cache_read_tokens": 51000,
            }
            # Parent conversation continues with step 3
            _write_transcript(
                app_brain,
                "conv-parent",
                [
                    shared_step_1,
                    shared_step_2,
                    {
                        "step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-21T08:02:00Z", "model": "gemini-4-neon-xhigh",
                        "input_tokens": 300, "output_tokens": 30, "cache_read_tokens": 52000,
                    },
                ],
            )
            # Forked child copies steps 1-2 verbatim and diverges at step 3
            _write_transcript(
                app_brain,
                "conv-fork-child",
                [
                    shared_step_1,
                    shared_step_2,
                    {
                        "step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-21T09:00:00Z", "model": "gemini-4-neon-xhigh",
                        "input_tokens": 400, "output_tokens": 40, "cache_read_tokens": 51500,
                    },
                ],
            )
            # Independent conversation at same timestamp as step 1 but different tokens must NOT collapse
            _write_transcript(
                app_brain,
                "conv-unrelated-same-sec",
                [
                    {
                        "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-21T08:00:00Z", "model": "gemini-4-neon-xhigh",
                        "input_tokens": 1001, "output_tokens": 100, "cache_read_tokens": 50000,
                    },
                ],
            )
            result = collect_antigravity_daily(Path(tmp), "Asia/Shanghai")

        self.assertTrue(result["scan_complete"])
        self.assertEqual(len(result["daily"]), 1)
        self.assertEqual(
            result["daily"][0]["models"][0],
            {
                "model": "gemini-4-neon",
                # shared1 (1000) + shared2 (500) + parent3 (300) + fork3 (400) + unrelated (1001)
                "input": 3201,
                # 100 + 50 + 30 + 40 + 100
                "output": 320,
                # 50000 + 51000 + 52000 + 51500 + 50000
                "cache_read": 254500,
                "cache_write": 0,
            },
        )

    def test_duagy_roots_merge_into_antigravity_gemini_totals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            official_app = home / ".gemini" / "antigravity" / "brain"
            duagy_app = home / ".duagy" / "gemini" / "antigravity" / "brain"
            duagy_cli = home / ".duagy" / "gemini" / "antigravity-cli" / "brain"
            duagy_ide = home / ".duagy" / "gemini" / "antigravity-ide" / "brain"

            shared_step = {
                "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-25T05:00:00Z", "model": "gemini-4-neon-xhigh",
                "input_tokens": 1000, "output_tokens": 200, "cache_read_tokens": 5000,
            }
            _write_transcript(official_app, "conv-official-1", [shared_step])
            _write_transcript(
                duagy_cli,
                "conv-duagy-cli-1",
                [
                    {
                        "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-25T05:11:05Z", "model": "gemini-4-neon-high",
                        "input_tokens": 400, "output_tokens": 50, "cache_read_tokens": 1000,
                    },
                    {
                        "step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-25T05:12:00Z", "model": "gemini-4-carbon-low",
                        "input_tokens": 29298, "output_tokens": 335, "cache_read_tokens": 0,
                    },
                ],
            )
            # DuAntigravity.app session includes a copied prefix from official plus new work
            _write_transcript(
                duagy_app,
                "conv-duagy-app-1",
                [
                    shared_step,
                    {
                        "step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-25T05:20:00Z", "model": "gemini-4-carbon-high",
                        "input_tokens": 702, "output_tokens": 65, "cache_read_tokens": 2000,
                    },
                ],
            )
            _write_transcript(
                duagy_ide,
                "conv-duagy-ide-1",
                [
                    {
                        "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-25T05:30:00Z", "model": "gemini-helium-low",
                        "input_tokens": 300, "output_tokens": 30, "cache_read_tokens": 600,
                    },
                ],
            )

            result = collect_antigravity_daily(home, "Asia/Shanghai")

        self.assertTrue(result["scan_complete"])
        self.assertEqual(result["scan_errors"], {"unreadable_files": 0, "invalid_json_lines": 0, "invalid_timestamps": 0})
        self.assertEqual(len(result["daily"]), 1)
        self.assertEqual(result["daily"][0]["date"], "2026-12-25")
        by_model = {m["model"]: m for m in result["daily"][0]["models"]}
        self.assertEqual(set(by_model), {"gemini-4-neon", "gemini-4-carbon", "gemini-helium"})
        # shared_step deduplicated across official + duagy_app; duagy_cli added into same gemini-4-neon
        self.assertEqual(by_model["gemini-4-neon"], {"model": "gemini-4-neon", "input": 1400, "output": 250, "cache_read": 6000, "cache_write": 0})
        # duagy_cli + duagy_app merged into same gemini-4-carbon
        self.assertEqual(by_model["gemini-4-carbon"], {"model": "gemini-4-carbon", "input": 30000, "output": 400, "cache_read": 2000, "cache_write": 0})
        self.assertEqual(by_model["gemini-helium"], {"model": "gemini-helium", "input": 300, "output": 30, "cache_read": 600, "cache_write": 0})

    def test_placeholder_enum_mapping_and_mid_session_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_brain = Path(tmp) / ".gemini" / "antigravity" / "brain"
            # Known placeholder (M535 -> gemini-4-neon) in a single-step transcript
            _write_transcript(
                app_brain,
                "conv-known-placeholder",
                [
                    {
                        "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-28T12:47:02Z", "model": "MODEL_PLACEHOLDER_M535",
                        "input_tokens": 5933, "output_tokens": 656, "cache_read_tokens": 74609,
                    },
                ],
            )
            # Unknown future placeholder mid-conversation inherits active declared model
            _write_transcript(
                app_brain,
                "conv-unknown-mid-session",
                [
                    {
                        "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-28T13:00:00Z", "model": "gemini-4-carbon-high",
                        "input_tokens": 1000, "output_tokens": 100, "cache_read_tokens": 2000,
                    },
                    {
                        "step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-28T13:01:00Z", "model": "MODEL_PLACEHOLDER_M999",
                        "input_tokens": 500, "output_tokens": 50, "cache_read_tokens": 1000,
                    },
                ],
            )
            # Conversation with ONLY an unknown placeholder fails closed by preserving the placeholder
            _write_transcript(
                app_brain,
                "conv-unknown-only",
                [
                    {
                        "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-28T14:00:00Z", "model": "MODEL_PLACEHOLDER_M999",
                        "input_tokens": 200, "output_tokens": 20, "cache_read_tokens": 0,
                    },
                ],
            )
            result = collect_antigravity_daily(Path(tmp), "Asia/Shanghai")

        by_model = {m["model"]: m for m in result["daily"][0]["models"]}
        self.assertEqual(
            by_model["gemini-4-neon"],
            {"model": "gemini-4-neon", "input": 5933, "output": 656, "cache_read": 74609, "cache_write": 0},
        )
        self.assertEqual(
            by_model["gemini-4-carbon"],
            {"model": "gemini-4-carbon", "input": 1500, "output": 150, "cache_read": 3000, "cache_write": 0},
        )
        self.assertEqual(
            by_model["model_placeholder_m999"],
            {"model": "model_placeholder_m999", "input": 200, "output": 20, "cache_read": 0, "cache_write": 0},
        )


if __name__ == "__main__":
    unittest.main()
