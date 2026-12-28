"""Pure functions that turn TaxDome's data into structured results. No browser here, so
everything in this module is covered by tests that run offline."""

from __future__ import annotations

import re
import unicodedata


def normalize(text: str | None) -> str:
    """Collapse whitespace and normalize unicode so names compare reliably."""
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", text).replace(" ", " ")
    return re.sub(r"\s+", " ", text).strip()


def split_folder_path(path: str | None) -> list[str]:
    """'Private/3. Tax/2025' -> ['Private', '3. Tax', '2025']. A literal slash in a folder name
    can be written as '\\/'."""
    if not path:
        return []
    parts, buf, i = [], [], 0
    while i < len(path):
        ch = path[i]
        if ch == "\\" and i + 1 < len(path) and path[i + 1] == "/":
            buf.append("/")
            i += 2
            continue
        if ch == "/":
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    parts.append("".join(buf))
    return [normalize(p) for p in parts if normalize(p)]


def _folder_node(d: dict, parent_path: str) -> dict:
    name = normalize(d.get("name"))
    return {
        "name": name,
        "type": "folder",
        "path": f"{parent_path}/{name}" if parent_path else name,
        "id": d.get("id"),
        "docs": d.get("doc_count"),
        "folders": d.get("dir_count"),
        "client_access": d.get("client_access_right"),
        "children": [],
    }


def _doc_node(d: dict, folder_path: str) -> dict:
    name = normalize(d.get("name"))
    return {
        "name": name,
        "type": "document",
        "path": f"{folder_path}/{name}",
        "folder": folder_path,
        "id": d.get("id"),
        "size": d.get("file_size"),
        "download_url": d.get("download_path"),
    }


def assemble_tree(
    top: list[dict],
    children: dict[int, list[dict]],
    docs: dict[int, list[dict]] | None = None,
) -> list[dict]:
    """Nest TaxDome directory records (and optionally document records) into a tree.

    top: the directories directly under the hidden documents root.
    children: directory id -> its child directory records.
    docs: directory id -> its document records (None = folders only).
    Folders come first, sorted by name, then documents, sorted by name; that matches the portal.
    'docs' on a folder is TaxDome's own count of everything beneath it.
    """

    def build(d: dict, parent_path: str) -> dict:
        node = _folder_node(d, parent_path)
        kids = sorted(children.get(d.get("id"), []), key=lambda x: normalize(x.get("name")).lower())
        node["children"] = [build(k, node["path"]) for k in kids]
        if docs is not None:
            files = sorted(docs.get(d.get("id"), []), key=lambda x: normalize(x.get("name")).lower())
            node["children"] += [_doc_node(f, node["path"]) for f in files]
        return node

    return [build(d, "") for d in sorted(top, key=lambda x: normalize(x.get("name")).lower())]


def iter_documents(node: dict):
    for n in iter_nodes(node.get("children", [])):
        if n["type"] == "document":
            yield n


_BAD_CHARS = re.compile(r'[/\\:\x00-\x1f]')


def safe_filename(name: str) -> str:
    """A name that is safe as one path component on macOS. Keeps the name readable."""
    n = _BAD_CHARS.sub("_", normalize(name)).strip()
    if n in {"", ".", ".."}:
        n = "_" + n
    return n[:240]


def iter_nodes(tree: list[dict]):
    for node in tree:
        yield node
        yield from iter_nodes(node.get("children", []))


def match_name(wanted: str, candidates: list[str]) -> str | None:
    """Exact match, then case-insensitive, then a unique case-insensitive prefix. Else None.
    Raises ValueError listing the options when the prefix match is ambiguous."""
    w = normalize(wanted)
    norm = [normalize(c) for c in candidates]
    for c, n in zip(candidates, norm):
        if n == w:
            return c
    for c, n in zip(candidates, norm):
        if n.lower() == w.lower():
            return c
    pref = [c for c, n in zip(candidates, norm) if n.lower().startswith(w.lower())]
    if len(pref) == 1:
        return pref[0]
    if len(pref) > 1:
        raise ValueError(f"'{wanted}' matches more than one folder: {pref}")
    return None


def resolve_path(tree: list[dict], path: str) -> dict:
    """Find the folder node for 'A/B/C'. Raises KeyError naming the segment that failed and
    the folders that were available there."""
    parts = split_folder_path(path)
    if not parts:
        raise KeyError("empty folder path")
    level = tree
    node = None
    for seg in parts:
        folders = [n for n in level if n["type"] == "folder"]
        try:
            hit = match_name(seg, [n["name"] for n in folders])
        except ValueError as e:
            raise KeyError(str(e)) from None
        if hit is None:
            raise KeyError(
                f"folder '{seg}' not found under '{node['path'] if node else '(root)'}'; "
                f"available: {[n['name'] for n in folders]}"
            )
        node = next(n for n in folders if n["name"] == hit)
        level = node.get("children", [])
    return node


def count_documents(node: dict) -> int:
    return sum(1 for _ in iter_documents(node))


_CODE_RE = re.compile(r"^[A-Z]{1,6}\d{1,4}$")


def looks_like_client_code(text: str) -> bool:
    return bool(_CODE_RE.match(normalize(text).upper()))


def score_client(query: str, name: str, code: str) -> float:
    """Rank a TaxDome search hit against what was asked. 1.0 = exact."""
    q = normalize(query).lower()
    n = normalize(name).lower()
    if q == (code or "").lower():
        return 1.0
    if q == n:
        return 0.95
    if q and q in n:
        return 0.85
    words = q.split()
    if words and all(any(w in nw for nw in n.split()) for w in words):
        return 0.75
    hits = sum(1 for w in words if w in n)
    return 0.5 * hits / len(words) if words else 0.0


def dialog_row_name(text: str | None) -> tuple[str, bool]:
    """A folder name button's text in the upload dialog -> (name, is_selected).
    A selected folder reads 'Name\\nSelected'."""
    lines = [normalize(x) for x in (text or "").splitlines() if normalize(x)]
    selected = bool(lines) and lines[-1].lower() == "selected"
    if selected:
        lines = lines[:-1]
    return (lines[0] if lines else ""), selected


def dialog_child_index(rows: list[dict], parent_idx: int | None, name: str) -> int | None:
    """Find a folder among the DIRECT children of rows[parent_idx] in the upload dialog.

    rows are the dialog's visible folder rows in order, each {'name', 'left'}; deeper folders
    sit further right. parent_idx None means the top level. Only the parent's own subtree is
    searched, so '1. PBC' under 2025 is never confused with '1. PBC' under 2024.
    Returns the row index, or None when the parent shows no such child (not expanded yet).
    Raises ValueError when the name matches more than one child.
    """
    if parent_idx is None:
        start, parent_left = 0, float("-inf")
    else:
        start, parent_left = parent_idx + 1, float(rows[parent_idx]["left"])
    end = start
    while end < len(rows) and float(rows[end]["left"]) > parent_left + 0.5:
        end += 1
    region = list(range(start, end))
    if not region:
        return None
    child_left = min(float(rows[i]["left"]) for i in region)
    children = [i for i in region if abs(float(rows[i]["left"]) - child_left) <= 0.5]
    hit = match_name(name, [rows[i]["name"] for i in children])
    if hit is None:
        return None
    return next(i for i in children if rows[i]["name"] == hit)


# ── contacts and proposals ───────────────────────────────────────────────────
# Both are allow-lists: only the fields named here leave the tool. TaxDome's contact records
# also carry an SSN field, internal notes and sign-in data, which are never passed on.


def _account(c: dict) -> dict:
    return {
        "code": c.get("code"),
        "name": c.get("account_name") or c.get("full_name"),
        "type": c.get("account_type"),
        "archived": bool(c.get("archived") or c.get("archived_at")),
        "id": c.get("id"),
    }


def _phones(c: dict) -> list[str]:
    out = []
    for opt in sorted(c.get("phone_number_options") or [], key=lambda o: not o.get("primary")):
        value = ((opt.get("phone_number") or {}).get("value") or "").strip()
        if value and value not in out:
            out.append(value)
    main = (c.get("phone_number") or "").strip()
    if main and main not in out:
        out.insert(0, main)
    return out


def contact_summary(c: dict) -> dict:
    emails = []
    for e in [c.get("email"), *(c.get("emails") or []), *[f.get("value") for f in c.get("custom_email_fields") or []]]:
        e = (e or "").strip()
        if e and e.lower() not in {x.lower() for x in emails}:
            emails.append(e)
    address = ", ".join(
        normalize(str(c.get(k))) for k in ("street_address", "city", "province", "zip", "country") if c.get(k)
    )
    return {
        "id": c.get("id"),
        "name": normalize(c.get("contact_name") or c.get("full_name")),
        "first_name": c.get("first_name"),
        "last_name": c.get("last_name"),
        "company": c.get("company_name"),
        "email": emails[0] if emails else None,
        "other_emails": emails[1:],
        "phones": _phones(c),
        "address": address or None,
        "tags": [t.get("name") for t in c.get("tags") or [] if t.get("name")],
        "accounts": [_account(a) for a in c.get("clients") or []],
    }


def contact_belongs_to(contact: dict, client_id: int) -> bool:
    return any(a.get("id") == client_id for a in contact.get("clients") or [])


def proposal_summary(p: dict) -> dict:
    sigs = p.get("signatures") or []
    signed_at = sorted(x["signed_at"] for x in sigs if x.get("signed_at"))
    return {
        "id": p.get("id"),
        "name": normalize(p.get("name")),
        "state": p.get("state"),
        "created_at": p.get("created_at"),
        "updated_at": p.get("updated_at"),
        "expires_at": p.get("expires_at"),
        "signed_at": signed_at[-1] if signed_at else None,
        "signatures": [
            {"email": x.get("email"), "signed": bool(x.get("signed") or x.get("signed_at")), "signed_at": x.get("signed_at")}
            for x in sigs
        ],
        "signature_requirements": p.get("signature_requirements"),
        "packages": p.get("packages_count"),
        "selected_package": p.get("selected_package_name"),
        "services": p.get("proposal_services_count"),
        "invoices": p.get("proposal_bills_count"),
        "recurring_invoices": p.get("proposal_recurring_invoices_count"),
        "client_id": p.get("client_id"),
    }


_DISPOSITION_RE = re.compile(r"filename\*=(?:UTF-8'')?([^;]+)|filename=\"?([^\";]+)\"?", re.I)


def filename_from_disposition(header: str | None, fallback: str) -> str:
    """Pick the file name out of a Content-Disposition header, preferring the UTF-8 form."""
    from urllib.parse import unquote

    if header:
        star = plain = None
        for m in _DISPOSITION_RE.finditer(header):
            if m.group(1):
                star = unquote(m.group(1).strip().strip('"'))
            elif m.group(2):
                plain = m.group(2).strip()
        name = star or plain
        if name:
            return safe_filename(name)
    return safe_filename(fallback)
