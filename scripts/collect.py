#!/usr/bin/env python3
"""Unified CLI for collecting local/account usage ledgers and building the static site.

Subcommands:
  local     Update data/machines/<machine_id>.json from local Codex, Antigravity, OpenCode, and DSH logs.
  accounts  Update data/accounts/cursor.json and data/accounts/oneapi.json (coordinator only).
  build     Deterministically reduce data/** into docs/ (usage.json, index.html, SVG cards).
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import tempfile
from pathlib import Path

from ledger.common import (
    DATA_DIR,
    DEFAULT_TZ,
    DOCS_DIR,
    PRICING_DATA_DIR,
    PUBLIC_DIR,
    resolve_machine_id,
)
from ledger.reducer import reduce_ledger
from ledger.site import build_site, render_html, render_png
from ledger.sources.oneapi import DEFAULT_DAYS as ONEAPI_DEFAULT_DAYS
from ledger.sources.oneapi import DEFAULT_STATUS_PATH as ONEAPI_DEFAULT_STATUS_PATH
from ledger.store import (
    update_cursor_ledger,
    update_machine_ledger,
    update_oneapi_ledger,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_local = sub.add_parser("local", help="update this Mac's data/machines/<id>.json")
    p_local.add_argument("--machine-id", default=None, help="stable machine ID (or AI_USAGE_MACHINE_ID)")
    p_local.add_argument("--hostname", default=socket.gethostname())
    p_local.add_argument("--home", default=str(Path.home()))
    p_local.add_argument("--data-dir", default=str(DATA_DIR))
    p_local.add_argument("--pricing-dir", default=str(PRICING_DATA_DIR))
    p_local.add_argument("--timezone", default=os.environ.get("AI_USAGE_TIMEZONE", DEFAULT_TZ))
    p_local.add_argument("--skip-codex", action="store_true")
    p_local.add_argument("--skip-antigravity", action="store_true")
    p_local.add_argument("--skip-external", action="store_true")

    p_acc = sub.add_parser("accounts", help="update data/accounts/cursor.json and oneapi.json")
    p_acc.add_argument("--home", default=str(Path.home()))
    p_acc.add_argument("--data-dir", default=str(DATA_DIR))
    p_acc.add_argument("--timezone", default=os.environ.get("AI_USAGE_TIMEZONE", DEFAULT_TZ))
    p_acc.add_argument("--oneapi-days", type=int, default=ONEAPI_DEFAULT_DAYS)
    p_acc.add_argument("--oneapi-since", default="")
    p_acc.add_argument("--oneapi-until", default="")
    p_acc.add_argument(
        "--oneapi-status-path",
        default=os.environ.get("ONEAPI_STATUS_PATH", str(ONEAPI_DEFAULT_STATUS_PATH)),
    )
    p_acc.add_argument("--notify", action="store_true", help="send macOS notification on One API auth/fetch failure")
    p_acc.add_argument("--skip-cursor", action="store_true")
    p_acc.add_argument("--skip-oneapi", action="store_true")

    p_build = sub.add_parser("build", help="reduce data/** into docs/ static site and SVG cards")
    p_build.add_argument("--data-dir", default=str(DATA_DIR))
    p_build.add_argument("--pricing-dir", default=str(PRICING_DATA_DIR))
    p_build.add_argument("--docs-dir", default=str(DOCS_DIR))
    p_build.add_argument("--public-dir", default=str(PUBLIC_DIR))
    p_build.add_argument("--timezone", default=os.environ.get("AI_USAGE_TIMEZONE", DEFAULT_TZ))
    p_build.add_argument("--fail-on-pricing-alert", action="store_true")
    p_build.add_argument("--html-out", default="", help="optional standalone self-contained offline HTML output")
    p_build.add_argument("--png-out", default="", help="optional headless-Chrome PNG render output")
    p_build.add_argument("--width", type=int, default=1440)
    p_build.add_argument("--height", type=int, default=2400)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "local":
        machine_id = resolve_machine_id(args.machine_id)
        result = update_machine_ledger(
            Path(args.data_dir).expanduser(),
            machine_id=machine_id,
            hostname=args.hostname,
            timezone=args.timezone,
            home=Path(args.home).expanduser(),
            pricing_dir=Path(args.pricing_dir).expanduser(),
            skip_codex=args.skip_codex,
            skip_antigravity=args.skip_antigravity,
            skip_external=args.skip_external,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.command == "accounts":
        data_dir = Path(args.data_dir).expanduser()
        summary: dict[str, object] = {}
        if not args.skip_cursor:
            cur = update_cursor_ledger(
                data_dir,
                home=Path(args.home).expanduser(),
                timezone=args.timezone,
            )
            summary["cursor"] = cur
            if cur["status"] != "fresh":
                print(f"WARN: Cursor refresh {cur['status']}: {cur['error']}", file=sys.stderr)
        if not args.skip_oneapi:
            status_path = Path(args.oneapi_status_path).expanduser() if args.oneapi_status_path else None
            oa = update_oneapi_ledger(
                data_dir,
                timezone=args.timezone,
                days=args.oneapi_days,
                since=args.oneapi_since,
                until=args.oneapi_until,
                status_path=status_path,
                notify=args.notify,
            )
            summary["oneapi"] = oa
            if oa["status"] != "fresh":
                print(f"WARN: One API refresh {oa['status']}: {oa['error']}", file=sys.stderr)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.command == "build":
        data_dir = Path(args.data_dir).expanduser()
        pricing_dir = Path(args.pricing_dir).expanduser()
        if args.html_out or args.png_out:
            public_ledger, audit = reduce_ledger(data_dir, pricing_dir, timezone=args.timezone)
            if args.fail_on_pricing_alert and audit["summary"]["attentionRequired"]:
                models = ", ".join(audit["summary"]["alertModels"])
                print(f"ERROR: unpriced models requiring attention: {models}", file=sys.stderr)
                return 2
            html_content = render_html(public_ledger)
            if args.html_out:
                html_path = Path(args.html_out).expanduser()
                html_path.parent.mkdir(parents=True, exist_ok=True)
                html_path.write_text(html_content, encoding="utf-8")
            if args.png_out:
                png_path = Path(args.png_out).expanduser()
                if args.html_out:
                    render_png(Path(args.html_out).expanduser(), png_path, args.width, args.height)
                else:
                    with tempfile.TemporaryDirectory() as tmp:
                        tmp_html = Path(tmp) / "report.html"
                        tmp_html.write_text(html_content, encoding="utf-8")
                        render_png(tmp_html, png_path, args.width, args.height)
            print(json.dumps({"days": len(public_ledger["days"]), "generatedAt": public_ledger["generatedAt"]}, indent=2))
            return 0

        try:
            summary = build_site(
                data_dir=data_dir,
                pricing_dir=pricing_dir,
                docs_dir=Path(args.docs_dir).expanduser(),
                public_dir=Path(args.public_dir).expanduser(),
                timezone=args.timezone,
                fail_on_pricing_alert=args.fail_on_pricing_alert,
            )
        except RuntimeError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
