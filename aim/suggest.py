"""aim suggest — semi-autonomous package recommender.

Calls the Claude API with the user's stated intent + detected environment +
available catalog, and returns ranked package recommendations. The CLI layer
then routes the user's choice through the normal `aim install` flow (always
with diff preview + confirmation — the model never applies anything directly).
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List

from aim.install import Package


API_URL = "https://api.anthropic.com/v1/messages"
DEFAULT_MODEL = "claude-haiku-4-5-20251001"


@dataclass
class Suggestion:
    package: str
    reason: str
    confidence: str  # "high" | "medium" | "low"


def build_prompt(intent: str, detected: List[Dict[str, Any]], catalog: List[Package]) -> str:
    detected_lines: List[str] = []
    for t in detected:
        if not t.get("found"):
            continue
        items = t.get("items", [])
        kinds: Dict[str, int] = {}
        for it in items:
            kinds[it.get("kind", "?")] = kinds.get(it.get("kind", "?"), 0) + 1
        kinds_str = ", ".join(f"{n} {k}" for k, n in sorted(kinds.items())) \
            if kinds else "(present)"
        detected_lines.append(f"- {t['name']}: {kinds_str}")

    catalog_lines: List[str] = []
    for p in catalog:
        targets = ", ".join(p.targets) if p.targets else "?"
        traits = ", ".join(p.traits) if p.traits else "(none)"
        tags = ", ".join(p.tags) if p.tags else "(none)"
        catalog_lines.append(
            f"- {p.name} (v{p.version}, targets: {targets})\n"
            f"    description: {p.description}\n"
            f"    tags: {tags}\n"
            f"    traits: {traits}"
        )

    return (
        "You are aim, a CLI package manager that installs persona/skill/rule "
        "bundles into AI coding agents (Claude Code, OpenAI Codex, Cursor, "
        "Gemini, etc.). Recommend at most 3 packages from the catalog that "
        "genuinely match the user's intent. If nothing matches, return an "
        "empty list — do not invent packages, do not stretch reasoning. "
        "Reasons must be one short sentence each, in the same language as "
        "the user's intent (Korean intent → Korean reason).\n\n"
        f"User intent:\n  {intent}\n\n"
        "Tools detected in environment:\n"
        + ("\n".join(detected_lines) if detected_lines else "  (none detected)")
        + "\n\n"
        "Available packages:\n"
        + ("\n".join(catalog_lines) if catalog_lines else "  (catalog empty)")
        + "\n\n"
        "Respond with ONLY a JSON object — no prose, no code fences:\n"
        '{"recommendations": [{"package": "<exact-name-from-catalog>", '
        '"reason": "<one short sentence>", "confidence": "high|medium|low"}]}'
    )


def call_claude(prompt: str, *, api_key: str, model: str = DEFAULT_MODEL,
                timeout: float = 30.0) -> str:
    body = json.dumps({
        "model": model,
        "max_tokens": 1024,
        "messages": [{"role": "user", "content": prompt}],
    }).encode("utf-8")
    req = urllib.request.Request(
        API_URL,
        data=body,
        headers={
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read())
    for block in data.get("content") or []:
        if block.get("type") == "text":
            return block.get("text", "")
    return ""


def parse_recommendations(raw: str) -> List[Suggestion]:
    text = raw.strip()
    # strip optional code fences
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    # extract first {...} block in case prose leaked in
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start:end + 1]
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError(f"could not parse model output as JSON: {e}\nraw: {raw!r}")
    out: List[Suggestion] = []
    for r in data.get("recommendations", []):
        out.append(Suggestion(
            package=r.get("package", "").strip(),
            reason=(r.get("reason") or "").strip(),
            confidence=(r.get("confidence") or "low").strip().lower(),
        ))
    return out


def get_api_key() -> str:
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key:
        raise RuntimeError(
            "ANTHROPIC_API_KEY is not set. Export it (or rely on ~/.bashrc) "
            "and retry, or use `aim install <pkg>` directly."
        )
    return key
