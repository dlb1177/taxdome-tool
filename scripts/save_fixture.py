"""Save one TaxDome public-API (v4) response as a redacted fixture.

    uv run python scripts/save_fixture.py <name> <raw.json>

Reads the raw response, removes every sensitive value (taxdome_tool.sensitive.redact, plus
card numbers, last-4s and bare 9- or 12+-digit numbers), writes fixtures/api/<name>.json and
deletes the raw file. Used once, before the API key expired (Dec 2026), to keep real response
shapes for matching the web app's own endpoints.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from taxdome_tool import sensitive
from taxdome_tool.sensitive import REMOVED, redact

# Organizer questions and checklist items carry their label under these keys too.
sensitive._LABEL_KEYS = sensitive._LABEL_KEYS + ("text", "question", "question_text", "prompt")

_CARD_WORDS = {"card", "last4", "cc", "iban", "swift", "pan"}
_DIGITS = re.compile(r"(?<![\d.])(\d{9}|\d{12,19})(?![\d.])")


def _extra(o):
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            words = set(re.split(r"[_\W]+", k.lower())) | {k.lower().replace("_", "")}
            if words & _CARD_WORDS and not isinstance(v, (dict, list)):
                out[k] = REMOVED
            else:
                out[k] = _extra(v)
        return out
    if isinstance(o, list):
        return [_extra(v) for v in o]
    if isinstance(o, str):
        return _DIGITS.sub(REMOVED, o)
    return o


def main() -> None:
    name, raw_path = sys.argv[1], Path(sys.argv[2])
    if not re.fullmatch(r"[a-z0-9_.-]+", name):
        sys.exit("name: lowercase letters, digits, _ . - only")
    text = raw_path.read_text()
    try:
        data = json.loads(text)
    except ValueError:
        start = min([i for i in (text.find("{"), text.find("[")) if i >= 0] or [0])
        data = json.loads(text[start:])
    clean = _extra(redact(data))
    out = Path(__file__).resolve().parent.parent / "fixtures" / "api" / f"{name}.json"
    out.write_text(json.dumps(clean, indent=2, ensure_ascii=False) + "\n")
    raw_path.unlink()
    print(f"saved {out} ({out.stat().st_size} bytes); raw deleted")


if __name__ == "__main__":
    main()
