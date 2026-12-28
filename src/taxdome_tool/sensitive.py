"""Fields the tool must never read, write or print: SSN, EIN, TIN, date of birth, bank and
account numbers. This module is the one place that decides what counts,
for `account`, `set-fields` and the HAR files `record` saves.

A name is sensitive when one of its words is on the list, so "Spouse SSN" and "date_of_birth"
are caught but "Return Filing Timeline" and "settings" are not. Besides the basic words
(ssn, social, ein, tin, birth, dob, bank, routing, account number), a few other names for
the same numbers are caught too: ITIN, FEIN, tax id, taxpayer id.
"""

from __future__ import annotations

import json
import re

REMOVED = "[removed]"

_WORDS = {
    "ssn", "ssns", "social", "ein", "tin", "birth", "dob", "bank", "routing",
    "itin", "fein", "birthdate", "birthday",
}
_PHRASES = [("account", "number"), ("account", "no"), ("acct", "number"), ("acct", "no"),
            ("tax", "id"), ("taxpayer", "id")]

_TOKEN_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
# 123-45-6789 (SSN, ITIN) and 12-3456789 (EIN), wherever they turn up in text.
_NUMBER_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b|\b\d{2}-\d{7}\b")


def _tokens(text: str) -> list[str]:
    return [t.lower() for t in _TOKEN_RE.findall(text or "")]


def is_sensitive(name: str | None) -> bool:
    toks = _tokens(name or "")
    if any(t in _WORDS for t in toks):
        return True
    return any(toks[i:i + 2] == list(p) for p in _PHRASES for i in range(len(toks) - 1))


def scrub_text(text: str) -> str:
    return _NUMBER_RE.sub(REMOVED, text)


# ── redacting whole JSON bodies (record's HAR files) ─────────────────────────

_LABEL_KEYS = ("name", "title", "label", "field_name", "custom_field_name")


def _labelled_sensitive(d: dict) -> bool:
    return any(isinstance(d.get(k), str) and is_sensitive(d[k]) for k in _LABEL_KEYS)


def _collect_ids(o, ids: set) -> None:
    if isinstance(o, dict):
        if _labelled_sensitive(o) and o.get("id") is not None:
            ids.add(o["id"])
        for v in o.values():
            _collect_ids(v, ids)
    elif isinstance(o, list):
        for v in o:
            _collect_ids(v, ids)


def _refs_sensitive(d: dict, ids: set) -> bool:
    # TaxDome's client record holds custom field values as {"id": <field id>, "value": ...},
    # apart from the definitions that carry the names.
    if d.get("id") in ids and ("value" in d or "values" in d):
        return True
    return any((k == "field_id" or k.endswith("_field_id")) and v in ids for k, v in d.items())


def _scrub(o, ids: set):
    if isinstance(o, dict):
        if _labelled_sensitive(o) or _refs_sensitive(o, ids):
            # Keep what names the field; drop every value it carries.
            return {k: (v if k in _LABEL_KEYS or k == "id" or k.endswith("_id") or k in ("type", "kind")
                        else REMOVED) for k, v in o.items()}
        return {k: (REMOVED if is_sensitive(k) else _scrub(v, ids)) for k, v in o.items()}
    if isinstance(o, list):
        return [_scrub(v, ids) for v in o]
    if isinstance(o, str):
        return scrub_text(o)
    return o


def redact(obj):
    """A copy of a parsed JSON body with every sensitive field's value removed.

    Two passes: first find the ids of fields whose name is sensitive, then remove values held
    under a sensitive name, or in an object that names a sensitive field, or that points at
    one by id (custom field values usually sit apart from the field's definition)."""
    ids: set = set()
    _collect_ids(obj, ids)
    return _scrub(obj, ids)


def redact_text_body(text: str) -> str:
    """A JSON body redacted with `redact`; anything else just has SSN/EIN-shaped numbers removed."""
    try:
        return json.dumps(redact(json.loads(text)), ensure_ascii=False)
    except (ValueError, TypeError):
        return scrub_text(text)
