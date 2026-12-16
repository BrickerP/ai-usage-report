"""Assemble the same dependency-free ledger for Pages and offline reports."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src" / "ledger"
SCRIPTS = (
    "theme", "cover", "start", "core", "scope", "pattern", "components",
    "chart", "rank", "selector", "records", "events",
)


def render_html(ledger: dict | None = None) -> str:
    template = (SOURCE / "template.html").read_text(encoding="utf-8")
    css = "\n".join((SOURCE / f"{name}.css").read_text(encoding="utf-8") for name in ("style", "v2", "cover"))
    js = "\n".join((SOURCE / f"{name}.js").read_text(encoding="utf-8") for name in SCRIPTS)
    payload = ""
    if ledger is not None:
        start = template.index('<script id="ledger-loader">')
        end = template.index("</script>", start) + len("</script>")
        template = template[:start] + template[end:]
        payload = json.dumps(ledger, ensure_ascii=False, allow_nan=False, separators=(",", ":")).replace("<", "\\u003c")
    return template.replace("/*STYLES*/", css).replace("/*SCRIPT*/", js).replace("__LEDGER_DATA__", payload)


def build_site() -> None:
    public = ROOT / "public"
    dest = ROOT / "docs"
    dest.mkdir(exist_ok=True)
    (dest / "index.html").write_text(render_html(), encoding="utf-8")
    for name in ("usage.json", "favicon.svg", "ai-usage-card-light.svg", "ai-usage-card-dark.svg"):
        shutil.copyfile(public / name, dest / name)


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


if __name__ == "__main__":
    build_site()
