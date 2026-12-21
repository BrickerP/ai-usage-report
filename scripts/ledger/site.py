"""Deterministic static site & README card builder (data/** -> docs/**)."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .common import (
    DATA_DIR,
    DEFAULT_TZ,
    DOCS_DIR,
    PRICING_DATA_DIR,
    PUBLIC_DIR,
    REPO_ROOT,
    SRC_LEDGER_DIR,
    write_json_atomic,
)
from .reducer import reduce_ledger

SCRIPTS = (
    "theme",
    "cover",
    "start",
    "core",
    "scope",
    "pattern",
    "components",
    "chart",
    "rank",
    "selector",
    "records",
    "events",
)


def render_html(ledger: dict[str, Any] | None = None, *, src_dir: Path = SRC_LEDGER_DIR) -> str:
    template = (src_dir / "template.html").read_text(encoding="utf-8")
    css = "\n".join((src_dir / f"{name}.css").read_text(encoding="utf-8") for name in ("style", "v2", "cover"))
    js = "\n".join((src_dir / f"{name}.js").read_text(encoding="utf-8") for name in SCRIPTS)
    payload = ""
    if ledger is not None:
        start = template.index('<script id="ledger-loader">')
        end = template.index("</script>", start) + len("</script>")
        template = template[:start] + template[end:]
        payload = json.dumps(
            ledger,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).replace("<", "\\u003c")
    return template.replace("/*STYLES*/", css).replace("/*SCRIPT*/", js).replace("__LEDGER_DATA__", payload)


def generate_readme_cards(usage_path: Path, output_dir: Path) -> None:
    script = REPO_ROOT / "scripts" / "generate_readme_cards.mjs"
    proc = subprocess.run(
        ["node", str(script), str(usage_path), str(output_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"generate_readme_cards.mjs failed: {proc.stderr.strip() or proc.stdout.strip()}")


def build_site(
    *,
    data_dir: Path = DATA_DIR,
    pricing_dir: Path = PRICING_DATA_DIR,
    docs_dir: Path = DOCS_DIR,
    public_dir: Path = PUBLIC_DIR,
    timezone: str = DEFAULT_TZ,
    fail_on_pricing_alert: bool = False,
) -> dict[str, Any]:
    """Reduce data/** into docs/usage.json, docs/index.html, docs/favicon.svg, and SVG cards."""
    public_ledger, pricing_audit = reduce_ledger(data_dir, pricing_dir, timezone=timezone)
    if fail_on_pricing_alert and pricing_audit["summary"]["attentionRequired"]:
        models = ", ".join(pricing_audit["summary"]["alertModels"])
        raise RuntimeError(f"pricing audit failed: unpriced models requiring attention: {models}")

    docs_dir.mkdir(parents=True, exist_ok=True)
    usage_path = docs_dir / "usage.json"
    write_json_atomic(usage_path, public_ledger, compact=True)
    (docs_dir / "index.html").write_text(render_html(), encoding="utf-8")
    favicon_src = public_dir / "favicon.svg"
    if favicon_src.is_file():
        shutil.copyfile(favicon_src, docs_dir / "favicon.svg")
    generate_readme_cards(usage_path, docs_dir)
    return {
        "days": len(public_ledger["days"]),
        "generatedAt": public_ledger["generatedAt"],
        "pricingVersion": public_ledger["pricingVersion"],
        "pricingAudit": pricing_audit["summary"],
        "docsDir": str(docs_dir),
    }


def chrome_path() -> str:
    candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    ]
    for candidate in candidates:
        if Path(candidate).exists():
            return candidate
    found = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chrome")
    if found:
        return found
    raise RuntimeError("No Chrome/Chromium executable found for image rendering")


def render_png(html_path: Path, output_path: Path, width: int, height: int) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    command = [
        chrome_path(),
        "--headless=new",
        "--disable-gpu",
        "--hide-scrollbars",
        "--no-first-run",
        "--no-default-browser-check",
        "--virtual-time-budget=20000",
        "--run-all-compositor-stages-before-draw",
        f"--window-size={width},{height}",
        f"--screenshot={output_path}",
        html_path.resolve().as_uri(),
    ]
    proc = subprocess.run(command, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"Chrome screenshot failed: {proc.stderr.strip()[:800]}")
    if not output_path.exists() or output_path.stat().st_size == 0:
        raise RuntimeError("Chrome did not create a PNG output")
