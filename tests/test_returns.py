"""Tax return delivery. No browser, no network; made-up deliveries shaped like the ones recorded
on TC2 and TC1 on Dec 17, 2026."""

import asyncio

import pytest

from taxdome_tool import returns as rt
from taxdome_tool.errors import ToolError

CLIENT = {"id": 77, "code": "EP1", "name": "Example, Pat"}
SHARED = {"id": 501, "path": "Firm docs shared with client/2026", "client_can_see": True}
PRIVATE = {"id": 502, "path": "Private/3. Tax/2026/3. Deliverables", "client_can_see": False}


def run(coro):
    return asyncio.run(coro)


def delivery(**kw):
    t = {"id": 900, "client_id": 77, "preparation_state": "created", "sent_to_client_at": None,
         "total_tax_return_amount": 755.0, "total_tax_return_refund_amount": 0.0, "invoice_position": None,
         "request_approval_message": None, "reminder": None, "approval": None,
         "delivery_preparation_ai_action": {"status": "failed"},
         "intro": {"title": "Your 2025 return", "body": "<p>Hi Pat,</p><p>See attached. SSN 123-45-6789</p>"},
         "document": {"id": 300, "name": "2025 Return.pdf"},
         "tax_return_document": {"document_id": 300, "bills": [], "signature_request": None}}
    t.update(kw)
    return t


def test_text_to_html_escapes_and_splits_paragraphs():
    assert rt.text_to_html("Hi <Pat> & co\nline two\n\nNext") == "<p>Hi &lt;Pat&gt; &amp; co<br>line two</p><p>Next</p>"
    assert rt.text_to_html("") == ""


def test_return_view_reads_state_intro_and_masks():
    v = rt.return_view(delivery(approval={"enabled": True, "status": "pending"},
                                reminder={"repeat_delay_days": 3, "repeat_count": 3}))
    assert v["state"] == "draft" and v["tax_due"] == 755.0 and v["approval"] == "pending"
    assert v["intro"]["title"] == "Your 2025 return" and "123-45-6789" not in v["intro"]["text"]
    assert v["reminders"] == {"every_days": 3, "count": 3} and v["ai_reading"] is None
    assert rt.return_row(delivery(preparation_state="rejected"))["state"] == "changes requested"


def test_send_body_matches_the_sidebar():
    assert rt.send_body("Thanks", True, 3, 3, False) == {"tax_return": {
        "preparation_state": "sent_to_client", "request_approval_message": "Thanks",
        "reminder_attributes": {"_destroy": False, "repeat_count": 3, "repeat_delay_days": 3},
        "reminder_enabled": True, "reminder_repeat_delay_days": 3, "reminder_repeat_count": 3}}
    off = rt.send_body("", False, 3, 3, True)["tax_return"]
    assert off["reminder_attributes"] == {"_destroy": True} and off["reminder_repeat_count"] is None
    assert off["signature_request"] == {"state_event": "request"}


def test_lock_body_and_pick_bill():
    assert rt.lock_body("41", False) == {"tax_return": {"invoice_id": 41, "lock": False}}
    bills = [{"id": 41, "invoice_number": "100200", "amount": 500}]
    assert rt.pick_bill(bills, "#100200")["id"] == 41 and rt.pick_bill(bills, 41)["id"] == 41
    with pytest.raises(ToolError):
        rt.pick_bill(bills, "999")


class Fake:
    def __init__(self, monkeypatch, t=None, folder=SHARED, emails=("pat@example.com",), unpaid=()):
        self.t = t or delivery()
        self.writes = []
        self.folder = folder

        async def get_client(s, ref):
            return CLIENT

        async def load_return(s, client, rid):
            return self.t

        async def _tree(s, client):
            return [], {self.folder["id"]: self.folder}

        async def load_doc(s, cid, did):
            return {"id": did, "name": "2025 Return.pdf", "doc_dir_id": self.folder["id"],
                    "deleted_at": "x" if self.t.get("_deleted") else None, "restore_path": self.folder["path"]}

        async def notify_emails(s, cid):
            return list(emails)

        async def unpaid_bills(s, cid, did):
            return list(unpaid)

        async def api(s, path, params=None):
            return {"tax_returns": [] if self.t.get("_deleted") else [self.t]}

        async def api_write(s, method, path, body=None, params=None):
            self.writes.append((method, path, body))
            if method == "PATCH" and path.endswith("/manage_document_lock"):
                tr = body["tax_return"]
                self.t["tax_return_document"]["bills"] = ([{"id": tr["invoice_id"], "invoice_number": "100200"}]
                                                          if tr["lock"] else [])
            elif method == "PATCH":
                self.t.update(preparation_state="sent_to_client", sent_to_client_at="2026-12-18T09:00:00")
            if method == "DELETE":
                self.t["_deleted"] = True
            return {}

        for name, fn in [("get_client", get_client), ("load_return", load_return), ("_tree", _tree),
                         ("load_doc", load_doc), ("notify_emails", notify_emails), ("unpaid_bills", unpaid_bills),
                         ("api", api), ("api_write", api_write)]:
            monkeypatch.setattr(rt, name, fn)


def test_send_dry_run_names_who_is_emailed(monkeypatch):
    f = Fake(monkeypatch)
    r = run(rt.return_send(None, "EP1", 900, message="Thanks", dry_run=True))
    assert r["sends_email"] is True and r["recipients"] == ["pat@example.com"]
    assert r["would_send"]["reminders"] == {"every_days": 3, "count": 3} and f.writes == []


def test_send_with_no_one_notified_says_no_email(monkeypatch):
    Fake(monkeypatch, emails=())
    r = run(rt.return_send(None, "EP1", 900, dry_run=True))
    assert r["sends_email"] is False and "emails no one" in r["message"]


def test_send_patches_and_verifies(monkeypatch):
    f = Fake(monkeypatch)
    r = run(rt.return_send(None, "EP1", 900, message="Thanks", reminders=False))
    assert f.writes[0][:2] == ("PATCH", "/api/v1/clients/77/tax_returns/900")
    assert f.writes[0][2]["tax_return"]["reminder_attributes"] == {"_destroy": True}
    assert r["verified"] is True and r["state"] == "sent"


@pytest.mark.parametrize("kw, folder, words", [
    ({"preparation_state": "approved"}, SHARED, "not a draft"),
    ({"delivery_preparation_ai_action": {"status": "in_progress"}}, SHARED, "still reading"),
    ({}, PRIVATE, "can't see"),
])
def test_send_refusals(monkeypatch, kw, folder, words):
    f = Fake(monkeypatch, t=delivery(**kw), folder=folder)
    with pytest.raises(ToolError) as e:
        run(rt.return_send(None, "EP1", 900))
    assert words in e.value.message and f.writes == []


def test_send_refuses_long_message_and_unplaced_invoice(monkeypatch):
    Fake(monkeypatch)
    with pytest.raises(ToolError):
        run(rt.return_send(None, "EP1", 900, message="x" * 301))
    Fake(monkeypatch, t=delivery(tax_return_document={"document_id": 300, "bills": [{"id": 1}]}))
    with pytest.raises(ToolError) as e:
        run(rt.return_send(None, "EP1", 900))
    assert "placement" in e.value.message


def test_send_requests_a_drafted_signature(monkeypatch):
    sr = {"signature_status": "created", "kba_required": False,
          "placeholders": [{"signer_email": "pat@example.com", "signer_name": "Pat", "state": "pending"}]}
    f = Fake(monkeypatch, t=delivery(tax_return_document={"document_id": 300, "bills": [], "signature_request": sr}))
    dry = run(rt.return_send(None, "EP1", 900, dry_run=True))
    assert dry["would_send"]["signature_request"]["signers"] == ["pat@example.com"]
    run(rt.return_send(None, "EP1", 900))
    assert f.writes[0][2]["tax_return"]["signature_request"] == {"state_event": "request"}


def test_lock_and_unlock(monkeypatch):
    f = Fake(monkeypatch, unpaid=[{"id": 41, "invoice_number": "100200", "amount": 500}])
    r = run(rt.return_lock(None, "EP1", 900, "100200"))
    assert f.writes[-1] == ("PATCH", "/api/v1/clients/77/tax_returns/900/manage_document_lock",
                            {"tax_return": {"invoice_id": 41, "lock": True}})
    assert r["verified"] is True
    with pytest.raises(ToolError):
        run(rt.return_lock(None, "EP1", 900, "100200"))
    r = run(rt.return_unlock(None, "EP1", 900))
    assert f.writes[-1][2] == {"tax_return": {"invoice_id": 41, "lock": False}} and r["verified"] is True
    assert run(rt.return_unlock(None, "EP1", 900))["changed"] is False


def test_delete_warns_when_sent_and_verifies(monkeypatch):
    f = Fake(monkeypatch, t=delivery(preparation_state="sent_to_client"))
    dry = run(rt.return_delete(None, "EP1", 900, dry_run=True))
    assert "portal" in dry["warning"] and f.writes == []
    r = run(rt.return_delete(None, "EP1", 900))
    assert f.writes == [("DELETE", "/api/v1/clients/77/tax_returns/900", None)]
    assert r["verified"] is True and r["document_in_trash"] is True


def test_intro_refused_once_sent(monkeypatch):
    Fake(monkeypatch, t=delivery(preparation_state="sent_to_client"))
    with pytest.raises(ToolError):
        run(rt.return_intro(None, "EP1", 900, "t", "x"))
