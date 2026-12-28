"""Contacts and proposals. Read-only: nothing here changes anything in TaxDome.

Same JSON calls the web app makes (see portal.py for the list). The proposal PDF is the one
TaxDome itself serves from the proposal row's Download item, fetched directly rather than
by clicking through that menu, which also holds Resend and Delete.
"""

from __future__ import annotations

from . import config, manifest, parsing
from .browser import Session
from .errors import BAD_ARGS, NOT_FOUND, TIMEOUT, ToolError
from .portal import api, api_pages, get_client

CONTACT_INCLUDES = ["email", "tags", "clients", "phone_number_options"]
PROPOSAL_INCLUDES = [
    "proposal_bills_count",
    "proposal_recurring_invoices_count",
    "proposal_services_count",
    "selected_package_name",
    "packages_count",
]
MAX_RESULTS = 50


# ── contacts ─────────────────────────────────────────────────────────────────


async def contacts(s: Session, query: str | None, client_ref: str | None = None) -> dict:
    query = parsing.normalize(query)
    if not query and not client_ref:
        raise ToolError(BAD_ARGS, "give a search (name, company or email) or --client")
    client = await get_client(s, client_ref) if client_ref else None
    raw = await api_pages(
        s,
        "/api/v1/firm/contacts",
        "contacts",
        {"q[search_text]": query, "q[s][]": "contact_name asc", "includes[]": CONTACT_INCLUDES},
    )
    if client:
        # TaxDome's contact list ignores a client filter, so filter on each contact's accounts.
        raw = [c for c in raw if parsing.contact_belongs_to(c, client["id"])]
    found = [parsing.contact_summary(c) for c in raw if not c.get("deleted_at")]
    result = {
        "ok": True,
        "query": query or None,
        "count": len(found),
        "contacts": found[:MAX_RESULTS],
    }
    if client:
        result["client"] = client["code"]
        result["client_name"] = client["name"]
    if len(found) > MAX_RESULTS:
        result["truncated"] = True
        result["message"] = f"showing the first {MAX_RESULTS} of {len(found)}; narrow the search"
    return result


# ── proposals ────────────────────────────────────────────────────────────────


async def proposals(s: Session, client_ref: str) -> dict:
    client = await get_client(s, client_ref)
    raw = await api_pages(
        s,
        "/api/v1/firm/proposals",
        "proposals",
        {"q[client_id_eq]": client["id"], "q[s][]": "created_at desc", "includes[]": PROPOSAL_INCLUDES},
    )
    items = [parsing.proposal_summary(p) for p in raw]
    for p in items:
        p.pop("client_id", None)
    return {
        "ok": True,
        "client": client["code"],
        "client_name": client["name"],
        "count": len(items),
        "proposals": items,
    }


async def proposal_pdf(s: Session, client_ref: str, proposal_id: str) -> dict:
    if not str(proposal_id).isdigit():
        raise ToolError(BAD_ARGS, f"proposal id must be a number (from `taxdome proposals`), got {proposal_id!r}")
    client = await get_client(s, client_ref)
    body = await api(s, f"/api/v1/firm/proposals/{proposal_id}")
    prop = parsing.proposal_summary(body.get("proposal") or body)
    if prop["client_id"] != client["id"]:
        raise ToolError(NOT_FOUND, f"proposal {proposal_id} does not belong to {client['code']}", client=client["code"])

    url = f"{config.BASE_URL}/api/v1/firm/proposals/{proposal_id}/download.pdf?download=true"
    try:
        r = await s.context.request.get(url, timeout=config.DOWNLOAD_TIMEOUT_MS)
    except Exception as e:  # noqa: BLE001
        raise ToolError(TIMEOUT, f"TaxDome did not send the PDF: {str(e).splitlines()[0]}") from None
    data = await r.body() if r.status == 200 else b""
    if r.status != 200 or not data.startswith(b"%PDF"):
        raise ToolError("download_failed", f"TaxDome did not return a PDF (HTTP {r.status})", proposal=int(proposal_id))

    job = manifest.new_job_dir(client["code"], f"proposal-{proposal_id}")
    name = parsing.filename_from_disposition(r.headers.get("content-disposition"), f"{prop['name'] or 'proposal'}.pdf")
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    dest = job / name
    dest.write_bytes(data)
    prop.pop("client_id", None)
    return {
        "ok": True,
        "client": client["code"],
        "client_name": client["name"],
        "proposal": prop,
        "name": name,
        "path": str(dest),
        "size": len(data),
        "download_dir": str(job),
    }
