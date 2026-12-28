"""Organizers and document checklists: list and read them, review or unreview organizer answers,
archive and restore organizers, and change, add or delete checklist items. Firm-side writes; none
of them emails the client.

The JSON calls, recorded Dec 17, 2026 on TC1's test organizer and checklist (Organizers tab, an
organizer's page, the Checklists tab and its Edit checklist sidebar):
  GET   /api/v1/clients/<cid>/organizers?q[archived_eq]=&includes[]=policy,document_checklist
  GET   /api/v1/firm/organizers/<id>?includes[]=organizer_template_version   questions, sections, answers
  POST  /api/v1/firm/organizers/<id>/check_answer    {"question_id", "client_id", "section_name"}   one tick
  POST  /api/v1/firm/organizers/<id>/uncheck_answer  same body                                        one untick
  POST  /api/v1/firm/organizers/<id>/batch_review_answers {"client_id", "is_reviewed": true, "question_ids"}
        "Review section". The page has no batch unreview: it unticks one answer at a time.
  POST  /api/v1/clients/<cid>/organizers/<id>/archive | /restore   -> 204
  GET   /api/v1/firm/document_checklists?q[client_id_eq]=<cid>&includes[]=total_items_count,...
  GET   /api/v1/firm/document_checklists/<id>   and   /<id>/items
  GET   /api/v1/firm/document_checklists/document_types   value/label pairs (w2 / W-2)
  PATCH /api/v1/firm/document_checklists/<id>  {"document_checklist": {checklist_type, name, period_kind,
        period_start_date, items: [{uuid, document_type, name, rollover_enabled} | {uuid, _destroy: true}]}}
        Edit checklist's Save. New items carry a new uuid made by the page.

Postponing an item and marking one "additional" are done by the client in the portal; no firm
page sends those calls, so the tool doesn't either.

Organizer answers to questions whose wording names an SSN, EIN, TIN, date of birth or bank or
account number are never returned; SSN- and EIN-shaped numbers are removed from every answer.
"""

from __future__ import annotations

import uuid as uuidlib

from . import parsing, sensitive
from .browser import Session
from .errors import AMBIGUOUS, BAD_ARGS, NOT_FOUND, REFUSED, ToolError
from .portal import api, api_pages, api_write, get_client

HIDDEN = "[hidden: sensitive]"
POSTPONE_NOTE = ("Postponing a checklist item, and marking one additional, are done by the client in "
                 "the portal; the firm side of TaxDome has no such action.")
NO_EMAIL = "TaxDome sends no email for this; a client who can see it sees the change in the portal."


# ── organizers: pure helpers (unit-tested) ───────────────────────────────────


def organizer_status(o: dict) -> str:
    if o.get("archived"):
        return "archived"
    if o.get("sealed") or o.get("is_sealed"):
        return "sealed"
    if o.get("finished"):
        return "submitted"
    return "pending"


def organizer_row(o: dict) -> dict:
    return {
        "id": o.get("id"),
        "name": o.get("name"),
        "status": organizer_status(o),
        "progress": f"{o.get('answered_available_questions_count') or 0} / {o.get('available_questions_count') or 0}",
        "checklist": (o.get("document_checklist") or {}).get("name"),
        "created_at": o.get("created_at"),
        "updated_at": o.get("updated_at"),
    }


def _option_texts(q: dict) -> dict[str, str]:
    vals = ((q.get("options") or {}).get("values")) or []
    return {str(v.get("id")): v.get("text") for v in vals if isinstance(v, dict)}


def answer_view(q: dict, value, doc_names: dict[int, str]):
    """An answer as the firm reads it: option text for selects, file names for uploads."""
    kind = q.get("kind")
    if value in (None, "", []):
        return None
    if kind in ("singleselect", "multiselect", "dropdown"):
        opts = _option_texts(q)
        vals = value if isinstance(value, list) else [value]
        texts = [opts.get(str(v), str(v)) for v in vals]
        return texts if kind == "multiselect" else texts[0]
    if kind == "document":
        ids = value if isinstance(value, list) else [value]
        return [doc_names.get(i, f"document {i}") for i in ids]
    if sensitive.is_sensitive(q.get("text")):
        return HIDDEN
    if isinstance(value, str):
        return sensitive.scrub_text(value)
    return value


def organizer_view(o: dict, doc_names: dict[int, str] | None = None, unanswered: bool = False) -> dict:
    """Sections and questions in the template's order, each with its answer. Repeated sections
    (a client's added copies) come after the first, numbered."""
    doc_names = doc_names or {}
    v = o.get("organizer_template_version") or {}
    sections = sorted(v.get("sections") or [], key=lambda s: (s.get("order") or 0, s.get("id") or 0))
    questions = sorted(v.get("questions") or [], key=lambda q: (q.get("order") or 0, q.get("id") or 0))
    answers = {(a.get("question_id"), a.get("section_copy_uuid")): a for a in o.get("answers") or []}
    out = []
    for sec in sections:
        qs = [q for q in questions if q.get("organizer_template_section_id") == sec.get("id")
              and q.get("kind") != "rich_text_block"]
        copies = [None]
        for a in o.get("answers") or []:
            cu = a.get("section_copy_uuid")
            if cu and cu not in copies and any(q.get("id") == a.get("question_id") for q in qs):
                copies.append(cu)
        for n, cu in enumerate(copies, 1):
            rows = []
            for q in qs:
                a = answers.get((q.get("id"), cu))
                ans = answer_view(q, a.get("value"), doc_names) if a else None
                if ans is None and not unanswered:
                    continue
                rows.append({"question_id": q.get("id"), "question": q.get("text"), "kind": q.get("kind"),
                             "required": bool(q.get("required")), "answer": ans,
                             "reviewed": bool(a and a.get("is_reviewed"))})
            name = sec.get("name") if n == 1 else f"{sec.get('name')} #{n}"
            out.append({"section": name, "questions": rows})
    return {
        **organizer_row(o),
        "answered": o.get("answered_available_questions_count"),
        "questions_shown_to_client": o.get("available_questions_count"),
        "reviewed": sum(1 for a in o.get("answers") or [] if a.get("is_reviewed")),
        "sections": out,
    }


def document_ids(o: dict) -> list[int]:
    kinds = {q.get("id"): q.get("kind") for q in (o.get("organizer_template_version") or {}).get("questions") or []}
    ids: list[int] = []
    for a in o.get("answers") or []:
        if kinds.get(a.get("question_id")) == "document":
            v = a.get("value")
            ids += [i for i in (v if isinstance(v, list) else [v]) if isinstance(i, int)]
    return ids


def pick_questions(o: dict, section: str | None, question_ids: list[int] | None) -> list[tuple[int, str]]:
    """(question id, section name) for answered questions: those given, or one section's, or all."""
    v = o.get("organizer_template_version") or {}
    sec_names = {s.get("id"): s.get("name") for s in v.get("sections") or []}
    qsec = {q.get("id"): sec_names.get(q.get("organizer_template_section_id")) for q in v.get("questions") or []}
    answered = [a.get("question_id") for a in o.get("answers") or [] if a.get("value") not in (None, "", [])]
    answered = list(dict.fromkeys(answered))
    if question_ids:
        missing = [q for q in question_ids if q not in qsec]
        if missing:
            raise ToolError(NOT_FOUND, f"no question {missing} in this organizer")
        unanswered = [q for q in question_ids if q not in answered]
        if unanswered:
            raise ToolError(REFUSED, f"questions {unanswered} have no answer to review")
        return [(q, qsec[q]) for q in question_ids]
    if section:
        names = [n for n in sec_names.values() if n]
        hit = parsing.match_name(section, names)
        if hit is None:
            raise ToolError(NOT_FOUND, f"no section '{section}'; sections: {names}")
        return [(q, hit) for q in answered if qsec.get(q) == hit]
    return [(q, qsec.get(q)) for q in answered]


# ── organizers: commands ─────────────────────────────────────────────────────


async def load_organizer(s: Session, client: dict, organizer_id) -> dict:
    if not str(organizer_id).strip().isdigit():
        raise ToolError(BAD_ARGS, "give the organizer's id from `taxdome organizers`")
    body = await api(s, f"/api/v1/firm/organizers/{int(organizer_id)}", {"includes[]": ["organizer_template_version"]})
    o = body.get("organizer") or body
    if o.get("client_id") != client["id"]:
        raise ToolError(NOT_FOUND, f"organizer {organizer_id} isn't {client['code']}'s")
    return o


async def organizers(s: Session, client_ref: str, archived: bool = False) -> dict:
    client = await get_client(s, client_ref)
    rows = await api_pages(s, f"/api/v1/clients/{client['id']}/organizers", "organizers", {
        "q[s][]": "updated_at desc", "q[archived_eq]": "true" if archived else "false",
        "includes[]": ["policy", "document_checklist"]})
    return {"ok": True, "client": client["code"], "client_name": client["name"], "archived": archived,
            "count": len(rows), "organizers": [organizer_row(o) for o in rows]}


async def organizer_show(s: Session, client_ref: str, organizer_id, unanswered: bool = False) -> dict:
    client = await get_client(s, client_ref)
    o = await load_organizer(s, client, organizer_id)
    names: dict[int, str] = {}
    for i in document_ids(o):
        try:
            d = await api(s, f"/api/v1/clients/{client['id']}/documents/{i}")
            names[i] = (d.get("document") or d).get("name")
        except ToolError as e:
            if e.code != NOT_FOUND:
                raise
            names[i] = f"document {i} (no longer in the documents tab)"
    return {"ok": True, "client": client["code"], "client_name": client["name"],
            "organizer": organizer_view(o, names, unanswered=unanswered)}


async def organizer_review(s: Session, client_ref: str, organizer_id, section: str | None = None,
                           question_ids: list[int] | None = None, unreview: bool = False,
                           dry_run: bool = False) -> dict:
    client = await get_client(s, client_ref)
    o = await load_organizer(s, client, organizer_id)
    picked = pick_questions(o, section, question_ids)
    state = {a.get("question_id"): bool(a.get("is_reviewed")) for a in o.get("answers") or []}
    want = not unreview
    todo = [(q, sec) for q, sec in picked if state.get(q) != want]
    texts = {q.get("id"): q.get("text") for q in (o.get("organizer_template_version") or {}).get("questions") or []}
    result = {"ok": True, "client": client["code"], "client_name": client["name"], "organizer": o.get("name"),
              "organizer_id": o.get("id"), "sends_email": False, "action": "unreview" if unreview else "review",
              "questions": [{"question_id": q, "section": sec, "question": texts.get(q)} for q, sec in todo],
              "already": len(picked) - len(todo)}
    if not todo:
        return {**result, "changed": False, "verified": True, "message": "nothing to change"}
    if dry_run:
        return {**result, "dry_run": True, "message": f"dry run: nothing changed. {NO_EMAIL}"}
    path = f"/api/v1/firm/organizers/{o['id']}"
    if unreview:
        for q, sec in todo:
            await api_write(s, "POST", f"{path}/uncheck_answer",
                            {"question_id": q, "client_id": client["id"], "section_name": sec})
    else:
        await api_write(s, "POST", f"{path}/batch_review_answers",
                        {"client_id": client["id"], "is_reviewed": True, "question_ids": [q for q, _ in todo]})
    back = await load_organizer(s, client, o["id"])
    after = {a.get("question_id"): bool(a.get("is_reviewed")) for a in back.get("answers") or []}
    result.update({"changed": True, "verified": all(after.get(q) == want for q, _ in todo)})
    return result


async def organizer_archive(s: Session, client_ref: str, organizer_id, restore: bool = False,
                            dry_run: bool = False) -> dict:
    client = await get_client(s, client_ref)
    o = await load_organizer(s, client, organizer_id)
    want = not restore
    result = {"ok": True, "client": client["code"], "client_name": client["name"], "sends_email": False,
              "organizer": organizer_row(o)}
    if bool(o.get("archived")) == want:
        return {**result, "changed": False, "verified": True,
                "message": f"it's already {'archived' if want else 'active'}"}
    if dry_run:
        return {**result, "dry_run": True, "message": "dry run: nothing changed. "
                + ("Archiving hides it from the client's list; restore brings it back." if want else NO_EMAIL)}
    await api_write(s, "POST", f"/api/v1/clients/{client['id']}/organizers/{o['id']}/{'archive' if want else 'restore'}")
    back = await load_organizer(s, client, o["id"])
    result.update({"changed": True, "organizer": organizer_row(back), "verified": bool(back.get("archived")) == want})
    return result


# ── checklists: pure helpers (unit-tested) ───────────────────────────────────


def checklist_row(c: dict) -> dict:
    return {
        "id": c.get("id"),
        "name": c.get("name"),
        "type": c.get("checklist_type"),
        "period": c.get("period"),
        "status": "draft" if not c.get("visible_to_client") else c.get("status"),
        "visible_to_client": bool(c.get("visible_to_client")),
        "progress": f"{c.get('completed_items_count') or 0} / {c.get('total_items_count') or 0}"
        if "total_items_count" in c else None,
        "organizers": [x.get("name") for x in c.get("linked_organizers") or []] if "linked_organizers" in c else None,
        "updated_at": c.get("updated_at"),
    }


def item_view(i: dict, doc_names: dict[int, str] | None = None) -> dict:
    out = {"uuid": i.get("uuid"), "type": i.get("document_type_name") or i.get("document_type"),
           "description": i.get("name"), "received": bool(i.get("completed")),
           "additional": bool(i.get("additional")), "rolls_over": bool(i.get("rollover_enabled"))}
    if i.get("document_id"):
        out["document"] = (doc_names or {}).get(i["document_id"], f"document {i['document_id']}")
    if i.get("missing_reason_type"):
        out["missing"] = {"reason": i.get("missing_reason_type"), "until": i.get("missing_reason_postpone_till"),
                          "comment": sensitive.scrub_text(i.get("missing_reason_comment") or "") or None}
    return out


def editor_items(items: list[dict]) -> list[dict]:
    """The items as Edit checklist's Save sends them back: every matched item, in order."""
    return [{"uuid": i["uuid"], "document_type": i.get("document_type"), "name": i.get("name") or "",
             "rollover_enabled": bool(i.get("rollover_enabled"))}
            for i in items if i.get("document_type") != "unmatched"]


def checklist_body(c: dict, items: list[dict]) -> dict:
    return {"document_checklist": {"checklist_type": c.get("checklist_type"), "items": items, "name": c.get("name"),
                                   "period_kind": c.get("period_kind"), "period_start_date": c.get("period_start_date")}}


def find_item(items: list[dict], ref: str) -> dict:
    ref = (ref or "").strip()
    hits = [i for i in items if ref in (i.get("uuid"), str(i.get("id")))]
    if not hits:
        low = ref.lower()
        hits = [i for i in items if (i.get("name") or "").strip().lower() == low]
    if not hits:
        raise ToolError(NOT_FOUND, f"no checklist item '{ref}'; give its uuid or exact description from checklist-show")
    if len(hits) > 1:
        raise ToolError(AMBIGUOUS, f"{len(hits)} items match '{ref}'; use the uuid",
                        candidates=[h.get("uuid") for h in hits])
    return hits[0]


def doc_type_value(types: list[dict], wanted: str) -> str:
    w = (wanted or "").strip().lower()
    for t in types:
        if w in ((t.get("value") or "").lower(), (t.get("label") or "").lower()):
            return t["value"]
    raise ToolError(BAD_ARGS, f"unknown document type '{wanted}'; e.g. "
                              + ", ".join(t.get("label") for t in types[:12]))


# ── checklists: commands ─────────────────────────────────────────────────────


async def _client_checklists(s: Session, client: dict) -> list[dict]:
    return await api_pages(s, "/api/v1/firm/document_checklists", "document_checklists", {
        "q[client_id_eq]": client["id"],
        "includes[]": ["completed_items_count", "total_items_count", "linked_organizers"]})


async def load_checklist(s: Session, client: dict, checklist_id) -> tuple[dict, list[dict]]:
    if not str(checklist_id).strip().isdigit():
        raise ToolError(BAD_ARGS, "give the checklist's id from `taxdome checklists`")
    cid = int(checklist_id)
    if cid not in [c.get("id") for c in await _client_checklists(s, client)]:
        raise ToolError(NOT_FOUND, f"checklist {checklist_id} isn't {client['code']}'s")
    c = (await api(s, f"/api/v1/firm/document_checklists/{cid}")).get("document_checklist") or {}
    items = (await api(s, f"/api/v1/firm/document_checklists/{cid}/items")).get("items") or []
    return c, items


async def checklists(s: Session, client_ref: str) -> dict:
    client = await get_client(s, client_ref)
    rows = [checklist_row(c) for c in await _client_checklists(s, client)]
    return {"ok": True, "client": client["code"], "client_name": client["name"], "count": len(rows), "checklists": rows}


async def checklist_show(s: Session, client_ref: str, checklist_id) -> dict:
    client = await get_client(s, client_ref)
    c, items = await load_checklist(s, client, checklist_id)
    names: dict[int, str] = {}
    for i in items:
        if i.get("document_id"):
            try:
                d = await api(s, f"/api/v1/clients/{client['id']}/documents/{i['document_id']}")
                names[i["document_id"]] = (d.get("document") or d).get("name")
            except ToolError as e:
                if e.code != NOT_FOUND:
                    raise
    return {"ok": True, "client": client["code"], "client_name": client["name"], "checklist": checklist_row(c),
            "items": [item_view(i, names) for i in items]}


async def _save_items(s: Session, client: dict, c: dict, items: list[dict], dry_run: bool, result: dict,
                      check) -> dict:
    result = {**result, "ok": True, "client": client["code"], "client_name": client["name"],
              "checklist": checklist_row(c), "sends_email": False}
    if c.get("visible_to_client"):
        result["client_sees_it"] = "this checklist is visible to the client: they see the change in the portal"
    if dry_run:
        return {**result, "dry_run": True, "message": f"dry run: nothing changed. {NO_EMAIL}"}
    await api_write(s, "PATCH", f"/api/v1/firm/document_checklists/{c['id']}", checklist_body(c, items))
    after = (await api(s, f"/api/v1/firm/document_checklists/{c['id']}/items")).get("items") or []
    result.update({"changed": True, "verified": bool(check(after))})
    return result


async def checklist_item_update(s: Session, client_ref: str, checklist_id, item: str, description: str | None = None,
                                document_type: str | None = None, rollover: bool | None = None,
                                postpone: str | None = None, dry_run: bool = False) -> dict:
    if postpone:
        raise ToolError(REFUSED, POSTPONE_NOTE)
    if description is None and document_type is None and rollover is None:
        raise ToolError(BAD_ARGS, "give --description, --type or --rollover")
    client = await get_client(s, client_ref)
    c, items = await load_checklist(s, client, checklist_id)
    it = find_item(items, item)
    if it.get("document_type") == "unmatched" or it.get("additional"):
        raise ToolError(REFUSED, "that item was added by the client; change it in TaxDome")
    body = editor_items(items)
    mine = next(b for b in body if b["uuid"] == it["uuid"])
    before = dict(mine)
    if description is not None:
        mine["name"] = description.strip()
    if document_type is not None:
        types = (await api(s, "/api/v1/firm/document_checklists/document_types")).get("document_types") or []
        mine["document_type"] = doc_type_value(types, document_type)
    if rollover is not None:
        mine["rollover_enabled"] = bool(rollover)
    if mine == before:
        return {"ok": True, "client": client["code"], "changed": False, "verified": True,
                "item": item_view(it), "message": "nothing to change"}

    def check(after):
        a = next((x for x in after if x.get("uuid") == it["uuid"]), {})
        others_same = all(any(x.get("uuid") == b["uuid"] for x in after) for b in body)
        return (a.get("name") or "") == mine["name"] and a.get("document_type") == mine["document_type"] \
            and bool(a.get("rollover_enabled")) == mine["rollover_enabled"] and others_same

    return await _save_items(s, client, c, body, dry_run, {"item": item_view(it), "before": before, "after": mine},
                             check)


async def checklist_item_add(s: Session, client_ref: str, checklist_id, document_type: str,
                             description: str = "", rollover: bool = True, dry_run: bool = False) -> dict:
    client = await get_client(s, client_ref)
    c, items = await load_checklist(s, client, checklist_id)
    types = (await api(s, "/api/v1/firm/document_checklists/document_types")).get("document_types") or []
    new = {"uuid": str(uuidlib.uuid4()), "document_type": doc_type_value(types, document_type),
           "name": (description or "").strip(), "rollover_enabled": bool(rollover)}
    body = editor_items(items) + [new]
    return await _save_items(s, client, c, body, dry_run, {"adding": new},
                             lambda after: any(x.get("uuid") == new["uuid"] for x in after))


async def checklist_item_delete(s: Session, client_ref: str, checklist_id, item: str, dry_run: bool = False) -> dict:
    client = await get_client(s, client_ref)
    c, items = await load_checklist(s, client, checklist_id)
    it = find_item(items, item)
    if it.get("document_type") == "unmatched" or it.get("additional"):
        raise ToolError(REFUSED, "that item was added by the client; remove it in TaxDome")
    body = [b for b in editor_items(items) if b["uuid"] != it["uuid"]] + [{"uuid": it["uuid"], "_destroy": True}]
    extra = {"deleting": item_view(it)}
    if it.get("document_id"):
        extra["file_kept"] = "the document uploaded for it stays in the client's documents"
    return await _save_items(s, client, c, body, dry_run, extra,
                             lambda after: not any(x.get("uuid") == it["uuid"] for x in after))
