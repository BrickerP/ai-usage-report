"""Single source of truth for model names, gateway aliases, families, and quota rates."""
from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Any

from .common import PRICING_DATA_DIR, safe_int

QUOTA_PER_CNY = 250_000
USD_PER_CNY = 0.14
GATEWAY_ALIASES_FILE = "gateway_aliases.json"

CLAUDE_MODEL_RE = re.compile(r"(?:^|[/,.:\\])claude(?=[-_.]|$)", re.IGNORECASE)
CODEX_MODEL_RE = re.compile(
    r"(?:^|[/,.:\\])(?:gpt|chatgpt|codex)(?=[-_.]|$)|"
    r"(?:^|[/,.:\\])o\d+(?=[-_.]|$)",
    re.IGNORECASE,
)
GEMINI_MODEL_RE = re.compile(r"(?:^|[/,.:\\])gemini(?=[-_.]|$)", re.IGNORECASE)
OWNED_MODEL_TOKEN_RE = re.compile(
    r"(?:^|[/,.:\\])(?P<model>(?:claude|gpt|chatgpt|codex|o\d+|gemini)(?:[-_.].*)?)$",
    re.IGNORECASE,
)

FAMILY_SPELLING = {
    "deepseek": "DeepSeek",
    "minimax": "MiniMax",
    "glm": "GLM",
    "ernie": "ERNIE",
}
OTHER_FAMILY_PREFIXES = {"legacy", "unclassified", "unknown", "auto", "unattributed", "comate"}


def quota_to_cny(quota: Any) -> float:
    return safe_int(quota) / QUOTA_PER_CNY


def quota_to_usd(quota: Any) -> float:
    return quota_to_cny(quota) * USD_PER_CNY


def canonical_gateway_name(model_name: Any) -> str:
    """Normalize a gateway model name while stripping provider prefixes on owned families."""
    raw = str(model_name or "").strip()
    if not raw:
        return ""
    normalized = re.sub(r"\s+", " ", raw.replace("\\", "/")).casefold()
    owned = OWNED_MODEL_TOKEN_RE.search(normalized)
    if owned:
        return owned.group("model")
    return normalized


def classify_gateway_owner(model_name: Any) -> str:
    """Classify a model name into claude | codex | gemini | oneapi | unclassified."""
    model = "-".join(str(model_name or "").split())
    if not model:
        return "unclassified"
    if CLAUDE_MODEL_RE.search(model):
        return "claude"
    if CODEX_MODEL_RE.search(model):
        return "codex"
    if GEMINI_MODEL_RE.search(model):
        return "gemini"
    return "oneapi"


def model_words(name: str) -> tuple[str, ...]:
    """Match formatting variants (case, width, spaces/hyphens/underscores) without dropping versions."""
    text = unicodedata.normalize("NFKC", name).casefold()
    return tuple(text.replace("-", " ").replace("_", " ").split())


def ledger_family(owner: str, name: str) -> str:
    """Map an owner ('codex' | 'claude' | 'gemini' | 'cursor' | 'oneapi') + model name to UI family."""
    if owner != "oneapi":
        return owner.title()
    words = model_words(name.rsplit("/", 1)[-1])
    if not words or words[0] in OTHER_FAMILY_PREFIXES:
        return "Other"
    return FAMILY_SPELLING.get(words[0], words[0].title())


def load_gateway_aliases(pricing_dir: Path = PRICING_DATA_DIR) -> dict[str, str]:
    path = pricing_dir / GATEWAY_ALIASES_FILE
    if not path.is_file():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    aliases = payload.get("aliases") if isinstance(payload, dict) else None
    if not isinstance(aliases, dict):
        raise ValueError(f"gateway alias file has no aliases object: {path}")
    return {str(k): str(v) for k, v in aliases.items()}


def apply_gateway_alias(model_id: Any, aliases: dict[str, str]) -> str:
    name = str(model_id or "").strip()
    return aliases.get(name, name or "unknown")
