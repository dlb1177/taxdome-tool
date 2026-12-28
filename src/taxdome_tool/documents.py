"""Documents and folders: rename, move, trash, restore, delete forever, share by email, read and
void a signature request; create, rename and move folders. Writes, firm only, except doc-notify
(emails the client) and doc-signature-void with --notify-client.

The JSON calls, recorded Dec 17, 2026 on TC1 and TC2 with test files (the Docs tab's row menus,
its Trash tab, the Signatures tab, and Share by email):
  GET   /api/v1/clients/<cid>/documents/<id>?includes[]=signature_request,tags,bills,policy   one document
  PATCH /api/v1/clients/<cid>/documents/<id>   {"document": {name, notes, tag_ids, bill_ids}}
        Edit info's Save. tag_ids and bill_ids replace the whole set, so the tool echoes them.
  POST  /api/v1/clients/<cid>/document_tree_nodes/move
        {"target_directory_id", "document_ids": [...], "directory_ids": [...]}   Move (files and folders)
        -> {"moved_document_ids", "not_moved_document_ids"}
  POST  /api/v1/clients/<cid>/document_tree_nodes/batch_destroy  {"document_ids": [id]}   Delete (to trash) -> 204
  GET   /api/v1/clients/<cid>/documents/trash?per=&page=   the Trash tab (restore_path, deleted_at, policy)
  POST  /api/v1/clients/<cid>/documents/<id>/restore         -> 204
  POST  /api/v1/clients/<cid>/documents/<id>/delete_forever  -> 204
  POST  /api/v1/clients/<cid>/sharing  {"sharing": {"document_ids", "third_parties": [], "message"}}
        "Send individual link by email". Emails the account's users who have notifications on.
  POST  /api/v1/clients/<cid>/documents/<id>/signature_request/void  {"notify_clients", "void_reason"} -> 204
  POST  /api/v3/firm/clients/<cid>/directories  {"directory": {"name", "parent_id"}}   New folder -> 201
  PATCH /api/v1/clients/<cid>/directories/<id>  {"directory": {"id", "name", "parent_id"}}   Edit -> 204
  GET   /api/v3/firm/clients/<cid>?identification=id&includes[]=emails_for_notifications   who Share emails

The list routes ignore q[id_eq], so one document is always read by its own route.
"""

from __future__ import annotations

from pathlib import PurePosixPath

from . import parsing
from .browser import Session
from .errors import AMBIGUOUS, BAD_ARGS, NOT_FOUND, REFUSED, ToolError
from .portal import _docs_in, api, api_pages, api_write, get_client, load_tree

DOC_INCLUDES = ["signature_request", "tags", "bills", "policy"]
PLACEHOLDER_KEYS = ("placeholders", "name_placeholders", "initials_placeholders", "date_placeholders",
                    "custom_placeholders")
UNDONE = "This can't be undone."


# ── pure helpers (unit-tested) ───────────────────────────────────────────────


def folder_index(tree: list[dict]) -> dict[int, dict]:
    """Folder id -> its tree node (path, client_access of its top folder as client_can_see)."""
    out = {}
    for top in tree:
        can_see = top.get("client_access") not in (None, "forbidden")
        for n in parsing.iter_nodes([top]):
            if n["type"] == "folder":
                out[n["id"]] = {**n, "client_can_see": can_see, "top": top["name"]}
    return out


def exact_folder(tree: list[dict], path: str) -> dict:
    """The folder at exactly this path (case aside). Writes don't take resolve_path's prefix
    matches, so a typo can't move something into the wrong folder."""
    try:
        node = parsing.resolve_path(tree, path)
    except KeyError as e:
        raise ToolError(NOT_FOUND, str(e).strip("'\"")) from None
    want = "/".join(parsing.split_folder_path(path)).lower()
    if node["path"].lower() != want:
        raise ToolError(NOT_FOUND, f"no folder is exactly '{path}' (closest: '{node['path']}'); give the full name")
    return node


def keep_extension(old: str, new: str) -> str:
    """A new name without the old one's extension gets it back, as the Edit info box does."""
    old_ext = PurePosixPath(old).suffix
    if old_ext and not new.lower().endswith(old_ext.lower()):
        return new + old_ext
    return new


def signature_view(sr: dict | None) -> dict | None:
    """Who has signed and who hasn't, from the request's placeholders. No placeholder values."""
    if not sr:
        return None
    signers: dict[str, dict] = {}
    for key in PLACEHOLDER_KEYS:
        for p in sr.get(key) or []:
            email = (p.get("signer_email") or "").lower()
            s = signers.setdefault(email, {"name": p.get("signer_name"), "email": p.get("signer_email"),
                                           "order": p.get("signer_order"), "fields": 0, "signed_fields": 0})
            s["fields"] += 1
            s["signed_fields"] += p.get("state") == "signed"
    rows = []
    for s in sorted(signers.values(), key=lambda x: (x["order"] is None, x["order"] or 0, x["email"] or "")):
        rows.append({"name": s["name"], "email": s["email"], "order": s["order"],
                     "signed": s["fields"] > 0 and s["signed_fields"] == s["fields"]})
    return {
        "status": sr.get("signature_status"),
        "state": sr.get("state"),
        "kind": sr.get("kind"),
        "kba_required": sr.get("kba_required"),
        "requested_at": sr.get("requested_at"),
        "first_signed_at": sr.get("first_signed_at"),
        "voided_at": sr.get("voided_at"),
        "signers": rows,
        # A voided request has no one left to sign.
        "pending": [] if sr.get("voided_at") or sr.get("signature_status") == "voided"
        else [r["email"] for r in rows if not r["signed"]],
    }


def doc_view(d: dict, folders: dict[int, dict] | None = None) -> dict:
    """What the tool shows of a document. A fixed list of fields; notes are left out."""
    f = (folders or {}).get(d.get("doc_dir_id")) or {}
    out = {
        "id": d.get("id"),
        "name": d.get("name"),
        "folder": f.get("path") or d.get("restore_path"),
        "client_can_see": f.get("client_can_see") if f else None,
        "locked": d.get("is_locked"),
        "sealed": d.get("is_sealed"),
        "tags": [t.get("name") for t in d.get("tags") or []],
        "uploaded_at": d.get("uploaded_at"),
        "in_trash": bool(d.get("deleted_at")),
    }
    if d.get("signature_request"):
        out["signature"] = (signature_view(d["signature_request"]) or {}).get("status")
    return out


def edit_body(d: dict, name: str) -> dict:
    """Edit info's Save, changing only the name: notes, tags and linked bills as they are."""
    return {"document": {"name": name, "notes": d.get("notes") or "",
                         "tag_ids": [t.get("id") for t in d.get("tags") or []],
                         "bill_ids": [b.get("id") for b in d.get("bills") or []]}}


def move_body(target_id: int, docs: list[int] | None = None, dirs: list[int] | None = None) -> dict:
    return {"target_directory_id": target_id, "document_ids": list(docs or []), "directory_ids": list(dirs or [])}


def is_inside(node_path: str, other_path: str) -> bool:
    a, b = node_path.lower(), other_path.lower()
    return b == a or b.startswith(a + "/")


# ── TaxDome reads ────────────────────────────────────────────────────────────


async def load_doc(s: Session, cid: int, doc_id) -> dict:
    body = await api(s, f"/api/v1/clients/{cid}/documents/{int(doc_id)}", {"includes[]": DOC_INCLUDES})
    return body.get("document") or body


async def trash_docs(s: Session, cid: int) -> list[dict]:
    return await api_pages(s, f"/api/v1/clients/{cid}/documents/trash", "documents", {"includes[]": ["policy"]})


async def _tree(s: Session, client: dict) -> tuple[list[dict], dict[int, dict]]:
    tree = await load_tree(s, client, include_documents=False)
    return tree, folder_index(tree)


async def find_doc(s: Session, client: dict, ref: str, tree: list[dict]) -> dict:
    """A document by id, or by its full path as `tree --documents` shows it."""
    ref = (ref or "").strip()
    if ref.isdigit():
        d = await load_doc(s, client["id"], ref)
        if d.get("client_id") not in (None, client["id"]):
            raise ToolError(NOT_FOUND, f"document {ref} isn't {client['code']}'s")
        return d
    parts = parsing.split_folder_path(ref)
    if len(parts) < 2:
        raise ToolError(BAD_ARGS, "give the document's id, or its full path, e.g. \"Private/3. Tax/2025/W-2.pdf\"")
    folder = exact_folder(tree, "/".join(parts[:-1]))
    name = parts[-1].lower()
    hits = [x for x in await _docs_in(s, client["id"], folder["id"]) if parsing.normalize(x.get("name")).lower() == name]
    if not hits:
        raise ToolError(NOT_FOUND, f"no document named '{parts[-1]}' in {folder['path']}")
    if len(hits) > 1:
        raise ToolError(AMBIGUOUS, f"{len(hits)} documents are named '{parts[-1]}' in {folder['path']}; use the id",
                        candidates=[h.get("id") for h in hits])
    return await load_doc(s, client["id"], hits[0]["id"])


async def notify_emails(s: Session, cid: int) -> list[str]:
    """Who "Send individual link by email" goes to: the account's users with notifications on."""
    body = await api(s, f"/api/v3/firm/clients/{cid}", {"identification": "id", "includes[]": ["emails_for_notifications"]})
    return list((body.get("client") or body).get("emails_for_notifications") or [])


def _base(client: dict, **kw) -> dict:
    return {"ok": True, "client": client["code"], "client_name": client["name"], "sends_email": False, **kw}


# ── document commands ────────────────────────────────────────────────────────


async def doc_rename(s: Session, client_ref: str, doc_ref: str, name: str, dry_run: bool = False) -> dict:
    client = await get_client(s, client_ref)
    tree, folders = await _tree(s, client)
    d = await find_doc(s, client, doc_ref, tree)
    if not parsing.normalize(name) or "/" in name:
        raise ToolError(BAD_ARGS, "give the new name, without slashes")
    new = keep_extension(d.get("name") or "", parsing.normalize(name))
    result = _base(client, document=doc_view(d, folders), before=d.get("name"), after=new)
    if new == d.get("name"):
        return {**result, "changed": False, "verified": True, "message": "it already has that name; nothing was sent"}
    if not (d.get("policy") or {}).get("can_update", True):
        raise ToolError(REFUSED, f"TaxDome doesn't allow renaming {d.get('name')} (sealed or signed?)")
    if dry_run:
        return {**result, "dry_run": True, "message": "dry run: nothing changed. Notes, tags and linked invoices stay"}
    await api_write(s, "PATCH", f"/api/v1/clients/{client['id']}/documents/{d['id']}", edit_body(d, new))
    back = await load_doc(s, client["id"], d["id"])
    kept = ([t.get("id") for t in back.get("tags") or []] == [t.get("id") for t in d.get("tags") or []]
            and [b.get("id") for b in back.get("bills") or []] == [b.get("id") for b in d.get("bills") or []])
    result.update({"changed": True, "after": back.get("name"), "document": doc_view(back, folders),
                   "verified": back.get("name") == new and kept})
    if back.get("name") != new:
        result["message"] = f"TaxDome saved it as '{back.get('name')}' (that name may be taken in the folder)"
    return result


async def doc_move(s: Session, client_ref: str, doc_ref: str, folder: str, dry_run: bool = False) -> dict:
    client = await get_client(s, client_ref)
    tree, folders = await _tree(s, client)
    d = await find_doc(s, client, doc_ref, tree)
    target = exact_folder(tree, folder)
    before = folders.get(d.get("doc_dir_id")) or {}
    after = folders[target["id"]]
    result = _base(client, document=doc_view(d, folders), from_folder=before.get("path"), to_folder=after["path"],
                   client_can_see_before=before.get("client_can_see"), client_can_see_after=after["client_can_see"])
    if d.get("doc_dir_id") == target["id"]:
        return {**result, "changed": False, "verified": True, "message": "it's already in that folder; nothing was sent"}
    warn = None
    if after["client_can_see"] and not before.get("client_can_see"):
        warn = (f"the client can see '{after['top']}': moving it there shows them this document "
                "(no email is sent)")
    elif before.get("client_can_see") and not after["client_can_see"]:
        warn = "this hides the document from the client"
    if warn:
        result["visibility_change"] = warn
    if dry_run:
        return {**result, "dry_run": True, "message": "dry run: nothing moved. A move is undone by moving it back"}
    answer = await api_write(s, "POST", f"/api/v1/clients/{client['id']}/document_tree_nodes/move",
                             move_body(target["id"], docs=[d["id"]]))
    back = await load_doc(s, client["id"], d["id"])
    ok = back.get("doc_dir_id") == target["id"] and d["id"] in (answer or {}).get("moved_document_ids", [d["id"]])
    result.update({"changed": True, "document": doc_view(back, folders), "verified": ok})
    return result


async def doc_trash(s: Session, client_ref: str, doc_ref: str, dry_run: bool = False) -> dict:
    client = await get_client(s, client_ref)
    tree, folders = await _tree(s, client)
    d = await find_doc(s, client, doc_ref, tree)
    result = _base(client, document=doc_view(d, folders))
    if d.get("deleted_at"):
        return {**result, "changed": False, "verified": True, "message": "it's already in the trash"}
    if not (d.get("policy") or {}).get("can_destroy", True):
        raise ToolError(REFUSED, f"TaxDome doesn't allow deleting {d.get('name')}")
    if dry_run:
        return {**result, "dry_run": True, "message": "dry run: nothing deleted. Trash can be restored with doc-restore"}
    await api_write(s, "POST", f"/api/v1/clients/{client['id']}/document_tree_nodes/batch_destroy",
                    {"document_ids": [d["id"]]})
    in_trash = next((x for x in await trash_docs(s, client["id"]) if x.get("id") == d["id"]), None)
    result.update({"changed": True, "in_trash": bool(in_trash), "restore_path": (in_trash or {}).get("restore_path"),
                   "verified": bool(in_trash),
                   "message": "moved to the client's trash; doc-restore puts it back where it was"})
    return result


async def trash(s: Session, client_ref: str) -> dict:
    client = await get_client(s, client_ref)
    rows = [{"id": x.get("id"), "name": x.get("name"), "restores_to": x.get("restore_path"),
             "deleted_at": x.get("deleted_at"),
             "can_restore": (x.get("policy") or {}).get("can_restore"),
             "can_delete_forever": (x.get("policy") or {}).get("can_destroy")}
            for x in await trash_docs(s, client["id"])]
    return {"ok": True, "client": client["code"], "client_name": client["name"], "count": len(rows), "trash": rows}


async def _in_trash(s: Session, client: dict, doc_id) -> dict:
    if not str(doc_id).strip().isdigit():
        raise ToolError(BAD_ARGS, "give the document's id from `taxdome trash`")
    hit = next((x for x in await trash_docs(s, client["id"]) if x.get("id") == int(doc_id)), None)
    if hit is None:
        raise ToolError(NOT_FOUND, f"document {doc_id} isn't in {client['code']}'s trash")
    return hit


async def doc_restore(s: Session, client_ref: str, doc_id, dry_run: bool = False) -> dict:
    client = await get_client(s, client_ref)
    t = await _in_trash(s, client, doc_id)
    result = _base(client, document={"id": t["id"], "name": t.get("name")}, restores_to=t.get("restore_path"))
    if not (t.get("policy") or {}).get("can_restore", True):
        raise ToolError(REFUSED, f"TaxDome doesn't allow restoring {t.get('name')}")
    if dry_run:
        return {**result, "dry_run": True, "message": "dry run: nothing restored"}
    await api_write(s, "POST", f"/api/v1/clients/{client['id']}/documents/{t['id']}/restore")
    back = await load_doc(s, client["id"], t["id"])
    tree, folders = await _tree(s, client)
    result.update({"changed": True, "document": doc_view(back, folders), "verified": not back.get("deleted_at")})
    return result


async def doc_delete_forever(s: Session, client_ref: str, doc_id, dry_run: bool = False) -> dict:
    client = await get_client(s, client_ref)
    t = await _in_trash(s, client, doc_id)
    result = _base(client, document={"id": t["id"], "name": t.get("name"), "was_in": t.get("restore_path"),
                                     "deleted_at": t.get("deleted_at")})
    if not (t.get("policy") or {}).get("can_destroy", True):
        raise ToolError(REFUSED, f"TaxDome doesn't allow deleting {t.get('name')} forever")
    if dry_run:
        return {**result, "dry_run": True,
                "message": f"dry run: nothing deleted. Deleting forever destroys the file. {UNDONE}"}
    await api_write(s, "POST", f"/api/v1/clients/{client['id']}/documents/{t['id']}/delete_forever")
    left = any(x.get("id") == t["id"] for x in await trash_docs(s, client["id"]))
    result.update({"deleted_forever": not left, "verified": not left})
    return result


async def doc_notify(s: Session, client_ref: str, doc_ref: str, message: str | None = None,
                     dry_run: bool = False) -> dict:
    client = await get_client(s, client_ref)
    tree, folders = await _tree(s, client)
    d = await find_doc(s, client, doc_ref, tree)
    view = doc_view(d, folders)
    if not view["client_can_see"]:
        raise ToolError(REFUSED, f"{d.get('name')} is in a folder the client can't see ({view['folder']}); "
                                 "move it to a shared folder first (doc-move)")
    if d.get("deleted_at"):
        raise ToolError(REFUSED, "that document is in the trash")
    recipients = await notify_emails(s, client["id"])
    if not recipients:
        raise ToolError(REFUSED, f"no one on {client['code']} has portal notifications on, so no one would be emailed")
    message = (message or "").strip()
    if len(message) > 550:
        raise ToolError(BAD_ARGS, f"the message is {len(message)} characters; TaxDome takes 550")
    result = {**_base(client, document=view, email_message=message or None), "sends_email": True, "recipients": recipients}
    if dry_run:
        return {**result, "dry_run": True,
                "message": f"dry run: nothing sent. Sending emails {', '.join(recipients)} a link to this document"}
    await api_write(s, "POST", f"/api/v1/clients/{client['id']}/sharing",
                    {"sharing": {"document_ids": [d["id"]], "third_parties": [], "message": message}})
    # TaxDome answers 204 and keeps no sent-email record the tool can read back.
    result.update({"sent": True, "verified": True,
                   "message": "TaxDome accepted it (204); it keeps no copy of the email to read back"})
    return result


async def doc_signature(s: Session, client_ref: str, doc_ref: str) -> dict:
    client = await get_client(s, client_ref)
    tree, folders = await _tree(s, client)
    d = await find_doc(s, client, doc_ref, tree)
    sig = signature_view(d.get("signature_request"))
    out = {"ok": True, "client": client["code"], "client_name": client["name"], "document": doc_view(d, folders),
           "signature_request": sig}
    if sig and d.get("void_reason"):
        sig["void_reason"] = d.get("void_reason")
    if not sig:
        out["message"] = "this document has no signature request"
    return out


async def doc_signature_void(s: Session, client_ref: str, doc_ref: str, reason: str, notify_client: bool = False,
                             dry_run: bool = False) -> dict:
    client = await get_client(s, client_ref)
    tree, folders = await _tree(s, client)
    d = await find_doc(s, client, doc_ref, tree)
    sig = signature_view(d.get("signature_request"))
    if not sig:
        raise ToolError(NOT_FOUND, f"{d.get('name')} has no signature request")
    if sig["status"] in ("voided", "signed") or sig["state"] == "voided":
        raise ToolError(REFUSED, f"the signature request is {sig['status']}; only one still waiting can be voided")
    if (d.get("policy") or {}).get("can_void_signature_request") is False:
        raise ToolError(REFUSED, "TaxDome doesn't allow voiding this signature request")
    reason = (reason or "").strip()
    if not reason:
        raise ToolError(BAD_ARGS, "give a --reason; TaxDome keeps it on the firm's record")
    recipients = sig["pending"] if notify_client else []
    result = {**_base(client, document=doc_view(d, folders), signature_request=sig), "sends_email": bool(recipients),
              "recipients": recipients}
    if dry_run:
        msg = f"dry run: nothing voided. Voiding stops every signer who hasn't signed. {UNDONE}"
        msg += f" Emails {', '.join(recipients)}" if recipients else " No email goes out (notify_client is off)"
        return {**result, "dry_run": True, "message": msg}
    await api_write(s, "POST", f"/api/v1/clients/{client['id']}/documents/{d['id']}/signature_request/void",
                    {"notify_clients": bool(notify_client), "void_reason": reason})
    back = await load_doc(s, client["id"], d["id"])
    after = signature_view(back.get("signature_request")) or {}
    result.update({"voided": True, "signature_request": after,
                   "verified": after.get("status") == "voided" or after.get("state") == "voided"})
    return result


# ── folder commands ──────────────────────────────────────────────────────────


TOP_LEVEL = ("top-level folders set what the client can see, so the tool leaves them alone; "
             "{verb} them in TaxDome")


def _split_new(path: str, verb: str = "create") -> tuple[str, str]:
    parts = parsing.split_folder_path(path)
    if len(parts) < 2:
        raise ToolError(REFUSED, TOP_LEVEL.format(verb=verb))
    return "/".join(parts[:-1]), parts[-1]


async def folder_create(s: Session, client_ref: str, path: str, dry_run: bool = False) -> dict:
    client = await get_client(s, client_ref)
    tree, folders = await _tree(s, client)
    parent_path, name = _split_new(path)
    parent = exact_folder(tree, parent_path)
    same = [c for c in parent["children"] if c["type"] == "folder" and c["name"].lower() == name.lower()]
    if same:
        raise ToolError(REFUSED, f"{parent['path']} already has a folder named '{same[0]['name']}'")
    result = _base(client, folder=f"{parent['path']}/{name}", client_can_see=folders[parent["id"]]["client_can_see"])
    if dry_run:
        return {**result, "dry_run": True, "message": "dry run: nothing created. It takes its top folder's privacy"}
    answer = await api_write(s, "POST", f"/api/v3/firm/clients/{client['id']}/directories",
                             {"directory": {"name": name, "parent_id": parent["id"]}})
    new_id = (answer.get("directory") or {}).get("id")
    tree2, _ = await _tree(s, client)
    hit = next((n for n in parsing.iter_nodes(tree2) if n["type"] == "folder" and n["id"] == new_id), None)
    result.update({"created": True, "id": new_id, "verified": bool(hit) and hit["path"] == result["folder"]})
    return result


async def folder_rename(s: Session, client_ref: str, folder: str, name: str, dry_run: bool = False) -> dict:
    client = await get_client(s, client_ref)
    tree, folders = await _tree(s, client)
    node = exact_folder(tree, folder)
    name = parsing.normalize(name)
    if not name or "/" in name:
        raise ToolError(BAD_ARGS, "give a folder name without slashes")
    parent_path, _ = _split_new(node["path"], "rename")
    parent = exact_folder(tree, parent_path)
    if name == node["name"]:
        return {**_base(client, folder=node["path"]), "changed": False, "verified": True,
                "message": "it already has that name; nothing was sent"}
    if any(c["type"] == "folder" and c["id"] != node["id"] and c["name"].lower() == name.lower()
           for c in parent["children"]):
        raise ToolError(REFUSED, f"{parent['path']} already has a folder named '{name}'")
    result = _base(client, folder=node["path"], after=f"{parent['path']}/{name}")
    if dry_run:
        return {**result, "dry_run": True, "message": "dry run: nothing renamed. What's inside stays"}
    await api_write(s, "PATCH", f"/api/v1/clients/{client['id']}/directories/{node['id']}",
                    {"directory": {"id": node["id"], "name": name, "parent_id": parent["id"]}})
    tree2, _ = await _tree(s, client)
    hit = next((n for n in parsing.iter_nodes(tree2) if n["type"] == "folder" and n["id"] == node["id"]), None)
    result.update({"changed": True, "verified": bool(hit) and hit["path"] == result["after"]})
    return result


async def folder_move(s: Session, client_ref: str, folder: str, to: str, dry_run: bool = False) -> dict:
    client = await get_client(s, client_ref)
    tree, folders = await _tree(s, client)
    node = exact_folder(tree, folder)
    _split_new(node["path"], "move")
    target = exact_folder(tree, to)
    if is_inside(node["path"], target["path"]):
        raise ToolError(REFUSED, "a folder can't be moved into itself or a folder inside it")
    parent_path = "/".join(parsing.split_folder_path(node["path"])[:-1])
    if target["path"].lower() == parent_path.lower():
        return {**_base(client, folder=node["path"]), "changed": False, "verified": True,
                "message": "it's already there; nothing was sent"}
    if any(c["type"] == "folder" and c["name"].lower() == node["name"].lower() for c in target["children"]):
        raise ToolError(REFUSED, f"{target['path']} already has a folder named '{node['name']}'; TaxDome would merge "
                                 "the two, so rename one first")
    before, after = folders[node["id"]]["client_can_see"], folders[target["id"]]["client_can_see"]
    result = _base(client, folder=node["path"], after=f"{target['path']}/{node['name']}", documents=node.get("docs"),
                   client_can_see_before=before, client_can_see_after=after)
    if after and not before:
        result["visibility_change"] = (f"the client can see '{folders[target['id']]['top']}': moving it there shows "
                                       f"them everything inside ({node.get('docs') or 0} documents; no email is sent)")
    elif before and not after:
        result["visibility_change"] = "this hides the folder and everything in it from the client"
    if dry_run:
        return {**result, "dry_run": True, "message": "dry run: nothing moved. A move is undone by moving it back"}
    await api_write(s, "POST", f"/api/v1/clients/{client['id']}/document_tree_nodes/move",
                    move_body(target["id"], dirs=[node["id"]]))
    tree2, _ = await _tree(s, client)
    hit = next((n for n in parsing.iter_nodes(tree2) if n["type"] == "folder" and n["id"] == node["id"]), None)
    result.update({"changed": True, "verified": bool(hit) and hit["path"] == result["after"]})
    return result

