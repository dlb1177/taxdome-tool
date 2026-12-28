"""Documents and folders (doc-*, folder-*, trash). No browser, no network; made-up files only.
Bodies are held to the shapes recorded on TC1 and TC2 on Dec 17, 2026."""

import asyncio

import pytest

from taxdome_tool import documents as dc
from taxdome_tool import parsing
from taxdome_tool.errors import ToolError

CLIENT = {"id": 77, "code": "EP1", "name": "Example, Pat"}


def run(coro):
    return asyncio.run(coro)


def tree():
    top = [
        {"id": 1, "name": "Client uploaded documents", "client_access_right": "read_write", "doc_count": 0, "dir_count": 0},
        {"id": 2, "name": "Firm docs shared with client", "client_access_right": "read", "doc_count": 1, "dir_count": 1},
        {"id": 3, "name": "Private", "client_access_right": "forbidden", "doc_count": 2, "dir_count": 1},
    ]
    children = {
        2: [{"id": 20, "name": "2026", "client_access_right": "inherited"}],
        3: [{"id": 30, "name": "3. Tax", "client_access_right": "inherited", "dir_count": 2}],
        30: [{"id": 31, "name": "2025", "client_access_right": "inherited"},
             {"id": 32, "name": "2026", "client_access_right": "inherited"}],
    }
    return parsing.assemble_tree(top, children)


def doc(**kw):
    d = {"id": 900, "name": "W-2 Example.pdf", "notes": "keep", "doc_dir_id": 31, "client_id": 77, "deleted_at": None,
         "tags": [{"id": 5, "name": "Reviewed"}], "bills": [{"id": 8}], "is_locked": False, "is_sealed": False,
         "policy": {"can_update": True, "can_destroy": True, "can_void_signature_request": True}}
    d.update(kw)
    return d


class Fake:
    """Stands in for TaxDome: one client, the tree above, documents by id, a trash list."""

    def __init__(self, monkeypatch, docs=None, trash=None, emails=("pat@example.com",)):
        self.docs = {d["id"]: d for d in (docs or [doc()])}
        self.trash = list(trash or [])
        self.writes = []
        self.emails = list(emails)

        async def get_client(s, ref):
            return CLIENT

        async def _tree(s, client):
            t = tree()
            return t, dc.folder_index(t)

        async def load_doc(s, cid, doc_id):
            return dict(self.docs[int(doc_id)])

        async def trash_docs(s, cid):
            return list(self.trash)

        async def notify_emails(s, cid):
            return self.emails

        async def api_write(s, method, path, body=None, params=None):
            self.writes.append((method, path, body))
            d = next((x for x in self.docs.values() if f"/documents/{x['id']}" in path), None)
            if method == "PATCH" and d:
                d["name"] = body["document"]["name"]
            if path.endswith("/move"):
                for i in body["document_ids"]:
                    self.docs[i]["doc_dir_id"] = body["target_directory_id"]
                return {"moved_document_ids": body["document_ids"], "not_moved_document_ids": []}
            if path.endswith("/batch_destroy"):
                for i in body["document_ids"]:
                    self.trash.append({"id": i, "name": self.docs[i]["name"], "restore_path": "Private/3. Tax/2025"})
            if path.endswith("/void"):
                d["signature_request"] = {**d["signature_request"], "state": "voided", "signature_status": "voided",
                                          "voided_at": "2026-12-17T22:44:39-05:00"}
            return {}

        for name, fn in [("get_client", get_client), ("_tree", _tree), ("load_doc", load_doc),
                         ("trash_docs", trash_docs), ("notify_emails", notify_emails), ("api_write", api_write)]:
            monkeypatch.setattr(dc, name, fn)


# ── pure helpers ─────────────────────────────────────────────────────────────


def test_folder_index_marks_what_the_client_sees():
    idx = dc.folder_index(tree())
    assert idx[20]["path"] == "Firm docs shared with client/2026" and idx[20]["client_can_see"] is True
    assert idx[31]["path"] == "Private/3. Tax/2025" and idx[31]["client_can_see"] is False
    assert idx[1]["client_can_see"] is True


def test_exact_folder_takes_no_prefix_matches():
    assert dc.exact_folder(tree(), "private/3. tax/2025")["id"] == 31
    with pytest.raises(ToolError) as e:
        dc.exact_folder(tree(), "Private/3. Tax/202")
    assert e.value.code == "not_found"


@pytest.mark.parametrize("old, new, want", [
    ("W-2.pdf", "W-2 2025", "W-2 2025.pdf"), ("W-2.pdf", "W-2 2025.PDF", "W-2 2025.PDF"), ("notes", "memo", "memo"),
])
def test_keep_extension(old, new, want):
    assert dc.keep_extension(old, new) == want


def test_edit_body_echoes_notes_tags_and_invoices():
    assert dc.edit_body(doc(), "New.pdf") == {"document": {"name": "New.pdf", "notes": "keep", "tag_ids": [5],
                                                           "bill_ids": [8]}}


def test_move_body_is_the_recorded_shape():
    assert dc.move_body(2700001, docs=[2900001]) == {"target_directory_id": 2700001,
                                                         "document_ids": [2900001], "directory_ids": []}


def test_signature_view_groups_fields_by_signer():
    sr = {"signature_status": "partially_signed", "state": "requested", "kba_required": False, "placeholders": [
        {"signer_email": "a@example.com", "signer_name": "A", "signer_order": 0, "state": "signed"},
        {"signer_email": "a@example.com", "signer_name": "A", "signer_order": 0, "state": "signed"},
        {"signer_email": "b@example.com", "signer_name": "B", "signer_order": 1, "state": "created", "value": "secret"},
        {"signer_email": "b@example.com", "signer_name": "B", "signer_order": 1, "state": "signed"},
    ]}
    v = dc.signature_view(sr)
    assert [(s["email"], s["signed"]) for s in v["signers"]] == [("a@example.com", True), ("b@example.com", False)]
    assert v["pending"] == ["b@example.com"] and "secret" not in str(v)
    assert dc.signature_view({**sr, "signature_status": "voided", "voided_at": "x"})["pending"] == []


def test_is_inside():
    assert dc.is_inside("Private/3. Tax", "Private/3. Tax/2025")
    assert not dc.is_inside("Private/3. Tax", "Private/3. Taxes")


# ── commands against the fake ────────────────────────────────────────────────


def test_rename_keeps_extension_and_echoes_tags(monkeypatch):
    f = Fake(monkeypatch)
    r = run(dc.doc_rename(None, "EP1", "900", "W-2 Example 2025"))
    assert f.writes == [("PATCH", "/api/v1/clients/77/documents/900",
                         {"document": {"name": "W-2 Example 2025.pdf", "notes": "keep", "tag_ids": [5], "bill_ids": [8]}})]
    assert r["verified"] is True and r["after"] == "W-2 Example 2025.pdf" and r["sends_email"] is False


def test_rename_dry_run_and_same_name_send_nothing(monkeypatch):
    f = Fake(monkeypatch)
    assert run(dc.doc_rename(None, "EP1", "900", "Other", dry_run=True))["dry_run"] is True
    assert run(dc.doc_rename(None, "EP1", "900", "W-2 Example"))["changed"] is False
    assert f.writes == []


def test_move_into_a_shared_folder_says_the_client_will_see_it(monkeypatch):
    f = Fake(monkeypatch)
    r = run(dc.doc_move(None, "EP1", "900", "Firm docs shared with client/2026", dry_run=True))
    assert r["client_can_see_before"] is False and r["client_can_see_after"] is True
    assert "shows them" in r["visibility_change"] and f.writes == []
    r = run(dc.doc_move(None, "EP1", "900", "Firm docs shared with client/2026"))
    assert f.writes[0][1] == "/api/v1/clients/77/document_tree_nodes/move" and r["verified"] is True


def test_trash_then_restore_and_delete_forever_only_from_trash(monkeypatch):
    f = Fake(monkeypatch)
    r = run(dc.doc_trash(None, "EP1", "900"))
    assert f.writes[-1] == ("POST", "/api/v1/clients/77/document_tree_nodes/batch_destroy", {"document_ids": [900]})
    assert r["verified"] is True and "restore" in r["message"]
    with pytest.raises(ToolError) as e:
        run(dc.doc_delete_forever(None, "EP1", "901"))
    assert e.value.code == "not_found"
    r = run(dc.doc_delete_forever(None, "EP1", "900", dry_run=True))
    assert "can't be undone" in r["message"]


def test_notify_needs_a_visible_folder_and_says_who_is_emailed(monkeypatch):
    f = Fake(monkeypatch)
    with pytest.raises(ToolError) as e:
        run(dc.doc_notify(None, "EP1", "900"))
    assert e.value.code == "refused" and "can't see" in e.value.message
    f.docs[900]["doc_dir_id"] = 20
    r = run(dc.doc_notify(None, "EP1", "900", "Your W-2 is up.", dry_run=True))
    assert r["sends_email"] is True and r["recipients"] == ["pat@example.com"] and r["email_message"] == "Your W-2 is up."
    run(dc.doc_notify(None, "EP1", "900", "Your W-2 is up."))
    assert f.writes == [("POST", "/api/v1/clients/77/sharing", {"sharing": {
        "document_ids": [900], "third_parties": [], "message": "Your W-2 is up."}})]


def test_notify_refuses_when_no_one_gets_notifications(monkeypatch):
    f = Fake(monkeypatch, emails=())
    f.docs[900]["doc_dir_id"] = 20
    with pytest.raises(ToolError):
        run(dc.doc_notify(None, "EP1", "900"))


def test_void_sends_the_recorded_body_and_emails_no_one_by_default(monkeypatch):
    sr = {"signature_status": "requested", "state": "requested", "placeholders": [
        {"signer_email": "pat@example.com", "signer_name": "Example, Pat", "state": "created"}]}
    f = Fake(monkeypatch, docs=[doc(signature_request=sr)])
    r = run(dc.doc_signature_void(None, "EP1", "900", "wrong file", dry_run=True))
    assert r["sends_email"] is False and "can't be undone" in r["message"]
    assert run(dc.doc_signature_void(None, "EP1", "900", "x", notify_client=True, dry_run=True))["recipients"] == [
        "pat@example.com"]
    r = run(dc.doc_signature_void(None, "EP1", "900", "wrong file"))
    assert f.writes == [("POST", "/api/v1/clients/77/documents/900/signature_request/void",
                         {"notify_clients": False, "void_reason": "wrong file"})]
    assert r["verified"] is True


def test_void_refuses_signed_or_voided(monkeypatch):
    Fake(monkeypatch, docs=[doc(signature_request={"signature_status": "signed", "state": "requested"})])
    with pytest.raises(ToolError) as e:
        run(dc.doc_signature_void(None, "EP1", "900", "x"))
    assert e.value.code == "refused"


def test_folder_writes_refuse_top_level_and_moves_into_themselves(monkeypatch):
    Fake(monkeypatch)
    for call in (dc.folder_create(None, "EP1", "New top"), dc.folder_rename(None, "EP1", "Private", "Mine"),
                 dc.folder_move(None, "EP1", "Private", "Firm docs shared with client")):
        with pytest.raises(ToolError) as e:
            run(call)
        assert e.value.code == "refused"
    with pytest.raises(ToolError):
        run(dc.folder_move(None, "EP1", "Private/3. Tax", "Private/3. Tax/2025"))
    with pytest.raises(ToolError):  # name already used in the parent
        run(dc.folder_create(None, "EP1", "Private/3. Tax/2025"))


def test_folder_move_dry_run_flags_visibility(monkeypatch):
    Fake(monkeypatch)
    r = run(dc.folder_move(None, "EP1", "Private/3. Tax/2025", "Firm docs shared with client/2026", dry_run=True))
    assert r["after"] == "Firm docs shared with client/2026/2025" and "shows" in r["visibility_change"]
