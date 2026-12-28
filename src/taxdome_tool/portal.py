"""TaxDome operations.

Reads (lookup, tree, download) use the same JSON calls the TaxDome web app makes for itself,
sent with the signed-in browser profile's cookies. They don't depend on page layout, which is
what broke the old scripts. Writes that a client may see (upload) go through the page UI.

The endpoints, as the web app uses them (December 2026):
  GET /api/v1/current_user                                   who is signed in (401 if not)
  GET /api/v1/clients/index_reduced?q[search_text]=...       client search
  GET /api/v3/firm/clients/<CODE>?identification=code        one client by code
  GET /api/v3/firm/clients/<id>/directories?q[parent_id_null]=true   hidden top folder
  GET /api/v3/firm/clients/<id>/directories?q[parent_id_eq]=<dir>    child folders
  GET /api/v3/firm/clients/<id>/documents?q[doc_dir_id_eq]=<dir>     documents in a folder
  GET /api/v1/firm/contacts?q[search_text]=...&includes[]=clients    contacts (records.py)
  GET /api/v1/firm/proposals?q[client_id_eq]=<id>                    a client's proposals
  GET /api/v1/firm/proposals/<id>                                    one proposal
  GET /api/v1/firm/proposals/<id>/download.pdf?download=true         TaxDome's own PDF of it
Each document carries download_path (a signed storage redirect) and file_size.
An unknown includes[] value makes TaxDome answer 403, so add includes one at a time.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from urllib.parse import quote, urlencode

from . import config, manifest, parsing
from .browser import Session, is_login_url
from .errors import (
    AMBIGUOUS,
    NOT_FOUND,
    REJECTED,
    SESSION_ENDED,
    SESSION_ENDED_MESSAGE,
    SIGNED_OUT,
    TIMEOUT,
    ToolError,
)

log = logging.getLogger("taxdome_tool")

PER_PAGE = 100


# ── JSON access ───────────────────────────────────────────────────────────────


def _url(path: str, params: dict | None = None) -> str:
    url = path if path.startswith("http") else config.BASE_URL + path
    if params:
        # Encoded here so list values become repeated keys (includes[]=a&includes[]=b).
        url += ("&" if "?" in url else "?") + urlencode(params, doseq=True)
    return url


def rejection_messages(body) -> list[str]:
    """TaxDome's own reasons from a 422 body, however it shapes them."""
    if not isinstance(body, dict):
        return [str(body)[:300]] if body else []
    out: list[str] = []
    errors = body.get("errors", body.get("error", body.get("message")))
    if isinstance(errors, dict):
        for field, msgs in errors.items():
            for m in msgs if isinstance(msgs, list) else [msgs]:
                text = (m.get("message") or m.get("detail") or json.dumps(m)) if isinstance(m, dict) else str(m)
                out.append(f"{field}: {text}" if field not in ("base", "error") else text)
    elif isinstance(errors, list):
        for m in errors:
            out.append((m.get("message") or m.get("detail") or json.dumps(m)) if isinstance(m, dict) else str(m))
    elif errors:
        out.append(str(errors))
    return out


async def _check(s: Session, r, method: str, path: str) -> None:
    """Turn a TaxDome HTTP status into the tool's error codes. Same for reads and writes."""
    if r.status in (401, 419) or (300 <= r.status < 400 and is_login_url(r.headers.get("location", ""))):
        raise ToolError(SIGNED_OUT, "TaxDome session has expired; run `taxdome login`")
    if r.status == 409:
        raise ToolError(SESSION_ENDED, SESSION_ENDED_MESSAGE)
    if r.status == 403:
        # Signed-out requests get 403 too. Tell that apart from a real permission refusal.
        if path != "/api/v1/current_user" and await _signed_in(s):
            verb = "read" if method == "GET" else "change"
            raise ToolError("forbidden", f"this TaxDome login is not allowed to {verb} {path}")
        raise ToolError(SIGNED_OUT, "TaxDome session has expired; run `taxdome login`")
    if r.status == 404:
        raise ToolError(NOT_FOUND, f"TaxDome has nothing at {path}")
    if r.status == 422:
        try:
            body = await r.json()
        except Exception:  # noqa: BLE001
            body = (await r.text())[:300]
        errors = rejection_messages(body)
        raise ToolError(REJECTED, "TaxDome refused the change: " + ("; ".join(errors) or "no reason given"),
                        errors=errors)
    if not 200 <= r.status < 300:
        raise ToolError("taxdome_error", f"TaxDome answered {r.status} for {method} {path}")


async def api(s: Session, path: str, params: dict | None = None) -> dict:
    try:
        r = await s.context.request.get(
            _url(path, params),
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
            max_redirects=0,
            timeout=config.NAV_TIMEOUT_MS,
        )
    except Exception as e:  # noqa: BLE001
        raise ToolError(TIMEOUT, f"TaxDome did not answer: {str(e).splitlines()[0]}") from None
    await _check(s, r, "GET", path)
    try:
        return await r.json()
    except Exception:  # noqa: BLE001
        raise ToolError("taxdome_error", f"TaxDome sent something other than JSON for {path}") from None


async def csrf_token(s: Session) -> str:
    """The CSRF token the web app sends with its writes, read the way the page reads it: from
    the csrf-token meta tag of an /app page. Cached on the session."""
    token = getattr(s, "_csrf", None)
    if token:
        return token
    if not s.page.url.startswith(config.BASE_URL + "/app"):
        await s.goto(config.BASE_URL + "/app")
    token = await s.page.evaluate(
        "() => document.querySelector('meta[name=\"csrf-token\"]')?.getAttribute('content') || null"
    )
    if not token:
        raise ToolError("selector_broken", "the /app page has no csrf-token meta tag; record a write and check "
                                           "where the web app now gets its X-CSRF-Token")
    s._csrf = token
    return token


async def api_write(s: Session, method: str, path: str, json_body: dict | None = None,
                    params: dict | None = None) -> dict:
    """Send one write exactly as the web app does (JSON body, X-CSRF-Token header) and return
    TaxDome's JSON answer ({} when it sends none)."""
    headers = {
        "Accept": "application/json",
        "X-Requested-With": "XMLHttpRequest",
        "X-CSRF-Token": await csrf_token(s),
    }
    if json_body is not None:  # the web app sends no Content-Type with an empty POST or DELETE
        headers["Content-Type"] = "application/json"
    try:
        r = await s.context.request.fetch(
            _url(path, params),
            method=method,
            headers=headers,
            data=json.dumps(json_body) if json_body is not None else None,
            max_redirects=0,
            timeout=config.NAV_TIMEOUT_MS,
        )
    except Exception as e:  # noqa: BLE001
        raise ToolError(TIMEOUT, f"TaxDome did not answer: {str(e).splitlines()[0]}") from None
    await _check(s, r, method, path)
    text = await r.text()
    if not text.strip():
        return {}
    try:
        return json.loads(text)
    except ValueError:
        raise ToolError("taxdome_error", f"TaxDome sent something other than JSON for {method} {path}") from None


async def _signed_in(s: Session) -> bool:
    try:
        await api(s, "/api/v1/current_user")
        return True
    except ToolError as e:
        if e.code == SIGNED_OUT:
            return False
        raise


async def api_pages(s: Session, path: str, key: str, params: dict) -> list[dict]:
    out, page = [], 1
    while True:
        body = await api(s, path, {**params, "per": PER_PAGE, "page": page})
        out.extend(body.get(key, []))
        meta = body.get("meta") or {}
        if page >= int(meta.get("total_pages") or 1):
            return out
        page += 1


# ── status ───────────────────────────────────────────────────────────────────


async def status(s: Session) -> dict:
    try:
        signed_in = await _signed_in(s)
    except ToolError as e:
        if e.code != SESSION_ENDED:
            raise
        # TaxDome answers 409 once, on the first call after another sign-in took the session.
        return {
            "ok": True,
            "signed_in": False,
            "reason": SESSION_ENDED,
            "portal": config.BASE_URL,
            "message": SESSION_ENDED_MESSAGE,
        }
    return {
        "ok": True,
        "signed_in": signed_in,
        "portal": config.BASE_URL,
        "message": "signed in" if signed_in else "signed out: run `taxdome login`",
    }


# ── clients ──────────────────────────────────────────────────────────────────


def _client_summary(c: dict) -> dict:
    return {
        "code": c.get("code"),
        "name": c.get("account_name") or c.get("full_name"),
        "type": c.get("account_type"),
        "archived": bool(c.get("archived") or c.get("archived_at")),
        "id": c.get("id"),
    }


async def search_clients(s: Session, query: str) -> list[dict]:
    hits = await api_pages(
        s,
        "/api/v1/clients/index_reduced",
        "clients",
        {"q[search_text]": query, "q[s][]": "account_name asc"},
    )
    found = [_client_summary(c) for c in hits]
    for f in found:
        f["score"] = round(parsing.score_client(query, f["name"] or "", f["code"] or ""), 2)
    found.sort(key=lambda f: (-f["score"], f["name"] or ""))
    return found


async def lookup(s: Session, query: str) -> dict:
    query = parsing.normalize(query)
    results = await search_clients(s, query)
    if not results and parsing.looks_like_client_code(query):
        try:
            results = [await get_client(s, query)]
        except ToolError as e:
            if e.code != NOT_FOUND:
                raise
    best = results[0] if results and (results[0]["score"] >= 0.85 or len(results) == 1) else None
    return {"ok": True, "query": query, "count": len(results), "best": best, "clients": results[:25]}


async def get_client(s: Session, code_or_name: str) -> dict:
    """Resolve a client code (TC1) or a name to one client. Names must match unambiguously."""
    q = parsing.normalize(code_or_name)
    if parsing.looks_like_client_code(q):
        try:
            body = await api(s, f"/api/v3/firm/clients/{quote(q.upper())}", {"identification": "code"})
            return {**_client_summary(body["client"]), "score": 1.0}
        except ToolError as e:
            if e.code != NOT_FOUND:
                raise
    results = await search_clients(s, q)
    if not results:
        raise ToolError(NOT_FOUND, f"no TaxDome client matches '{code_or_name}'")
    top = results[0]
    exact = [r for r in results if r["score"] >= 0.95]
    if len(exact) == 1:
        return exact[0]
    if len(results) == 1 and top["score"] >= 0.75:
        return top
    raise ToolError(
        AMBIGUOUS,
        f"'{code_or_name}' matches more than one client; pass the client code",
        candidates=[{"code": r["code"], "name": r["name"]} for r in results[:10]],
    )


# ── folders ──────────────────────────────────────────────────────────────────


async def _child_dirs(s: Session, client_id: int, parent_id: int) -> list[dict]:
    return await api_pages(
        s, f"/api/v3/firm/clients/{client_id}/directories", "directories", {"q[parent_id_eq]": parent_id}
    )


async def _docs_in(s: Session, client_id: int, dir_id: int) -> list[dict]:
    return await api_pages(
        s,
        f"/api/v3/firm/clients/{client_id}/documents",
        "documents",
        {"q[doc_dir_id_eq]": dir_id, "q[s][]": "name asc"},
    )


async def load_tree(s: Session, client: dict, include_documents: bool) -> list[dict]:
    """The client's folders (and optionally documents) as nested nodes, top folders first."""
    cid = client["id"]
    roots = await api(s, f"/api/v3/firm/clients/{cid}/directories", {"q[parent_id_null]": "true"})
    roots = roots.get("directories", [])
    if not roots:
        raise ToolError(NOT_FOUND, f"{client['code']} has no documents area")
    root = roots[0]

    children: dict[int, list[dict]] = {}
    docs: dict[int, list[dict]] = {}

    async def walk(d: dict) -> None:
        if (d.get("dir_count") or 0) > 0 or d is root:
            kids = await _child_dirs(s, cid, d["id"])
            children[d["id"]] = kids
            for k in kids:
                await walk(k)
        if include_documents and (d.get("doc_count") or 0) > 0:
            docs[d["id"]] = await _docs_in(s, cid, d["id"])

    await walk(root)
    return parsing.assemble_tree(children.get(root["id"], []), children, docs if include_documents else None)


async def tree(s: Session, client_ref: str, include_documents: bool = False) -> dict:
    client = await get_client(s, client_ref)
    nodes = await load_tree(s, client, include_documents)
    return {
        "ok": True,
        "client": client["code"],
        "client_name": client["name"],
        "documents_listed": include_documents,
        "total_docs": sum(n.get("docs") or 0 for n in nodes),
        "tree": nodes,
    }


# ── download ─────────────────────────────────────────────────────────────────


def _unique_path(folder: Path, name: str) -> Path:
    safe = parsing.safe_filename(name)
    p = folder / safe
    stem, suffix, n = p.stem, p.suffix, 1
    while p.exists():
        n += 1
        p = folder / f"{stem} ({n}){suffix}"
    return p


async def download(s: Session, client_ref: str, folder: str | None) -> dict:
    client = await get_client(s, client_ref)
    nodes = await load_tree(s, client, include_documents=True)
    if folder:
        try:
            target = parsing.resolve_path(nodes, folder)
        except KeyError as e:
            raise ToolError(NOT_FOUND, str(e).strip("'\""), client=client["code"]) from None
        scope = [target]
        base_path = target["path"]
    else:
        scope = nodes
        base_path = ""

    wanted = [d for n in scope for d in parsing.iter_documents(n)]
    expected_total = sum(n.get("docs") or 0 for n in scope)

    job = manifest.new_job_dir(client["code"], folder)
    files_dir = job / "files"
    files_dir.mkdir()
    failures = []
    for doc in wanted:
        rel_folder = doc["folder"][len(base_path) :].lstrip("/") if base_path else doc["folder"]
        dest_dir = files_dir / Path(*[parsing.safe_filename(p) for p in rel_folder.split("/") if p])
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = _unique_path(dest_dir, doc["name"])
        try:
            r = await s.context.request.get(doc["download_url"], timeout=config.DOWNLOAD_TIMEOUT_MS)
            if r.status != 200:
                raise ToolError("download_failed", f"HTTP {r.status}")
            body = await r.body()
            dest.write_bytes(body)
            if doc.get("size") is not None and len(body) != doc["size"]:
                failures.append({"name": doc["name"], "folder": doc["folder"], "reason": "size mismatch"})
        except Exception as e:  # noqa: BLE001
            reason = e.message if isinstance(e, ToolError) else type(e).__name__
            failures.append({"name": doc["name"], "folder": doc["folder"], "reason": reason})

    files = manifest.build_manifest(files_dir)
    for f in files:
        f["taxdome_folder"] = "/".join(p for p in (base_path, f["folder"]) if p)
    complete = not failures and len(files) == len(wanted) == expected_total
    result = {
        "ok": not failures,
        "client": client["code"],
        "client_name": client["name"],
        "folder": base_path or "(whole client)",
        "download_dir": str(files_dir),
        "file_count": len(files),
        "expected_count": expected_total,
        "complete": complete,
        "total_bytes": sum(f["size"] for f in files),
        "files": files,
    }
    if failures:
        result["error"] = "download_incomplete"
        result["failures"] = failures
    elif not complete:
        result["warning"] = (
            f"TaxDome counts {expected_total} documents here but {len(wanted)} were listed; "
            "some may be hidden from this login"
        )
    return result
