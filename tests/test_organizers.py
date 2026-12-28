"""Organizers and checklists. No browser, no network; a made-up organizer. Bodies are held to
the shapes recorded on TC1 on Dec 17, 2026."""

import asyncio

import pytest

from taxdome_tool import organizers as og
from taxdome_tool.errors import ToolError

CLIENT = {"id": 77, "code": "EP1", "name": "Example, Pat"}


def run(coro):
    return asyncio.run(coro)


def organizer(**kw):
    o = {
        "id": 600, "client_id": 77, "name": "Entity Tax Organizer", "archived": False, "finished": False, "sealed": False,
        "available_questions_count": 6, "answered_available_questions_count": 4,
        "organizer_template_version": {
            "sections": [{"id": 2, "name": "Financials", "order": 1}, {"id": 1, "name": "Basics", "order": 0}],
            "questions": [
                {"id": 11, "organizer_template_section_id": 1, "order": 0, "kind": "text", "text": "Entity legal name", "required": True},
                {"id": 12, "organizer_template_section_id": 1, "order": 1, "kind": "singleselect", "text": "Prepared last year?",
                 "options": {"values": [{"id": "y", "text": "Yes"}, {"id": "n", "text": "No"}]}},
                {"id": 13, "organizer_template_section_id": 1, "order": 2, "kind": "text", "text": "Owner SSN"},
                {"id": 14, "organizer_template_section_id": 1, "order": 3, "kind": "rich_text_block", "text": "Intro"},
                {"id": 21, "organizer_template_section_id": 2, "order": 0, "kind": "document", "text": "Upload bank statements"},
                {"id": 22, "organizer_template_section_id": 2, "order": 1, "kind": "multiselect", "text": "Which apply?",
                 "options": {"values": [{"id": "a", "text": "Loans"}, {"id": "b", "text": "Payroll"}]}},
                {"id": 23, "organizer_template_section_id": 2, "order": 2, "kind": "text", "text": "Notes"},
            ]},
        "answers": [
            {"question_id": 11, "value": "Example LLC", "is_reviewed": True, "section_copy_uuid": None},
            {"question_id": 12, "value": "y", "is_reviewed": False, "section_copy_uuid": None},
            {"question_id": 13, "value": "123-45-6789", "is_reviewed": False, "section_copy_uuid": None},
            {"question_id": 21, "value": [901, 902], "is_reviewed": False, "section_copy_uuid": None},
            {"question_id": 22, "value": ["a", "b"], "is_reviewed": False, "section_copy_uuid": None},
            {"question_id": 23, "value": "EIN is 12-3456789", "is_reviewed": False, "section_copy_uuid": None},
            {"question_id": 23, "value": "second copy", "is_reviewed": False, "section_copy_uuid": "c-2"},
        ],
    }
    o.update(kw)
    return o


def test_organizer_view_orders_sections_and_reads_answers():
    v = og.organizer_view(organizer(), {901: "Jan.pdf"})
    assert [s["section"] for s in v["sections"]] == ["Basics", "Financials", "Financials #2"]
    basics = {q["question"]: q["answer"] for q in v["sections"][0]["questions"]}
    assert basics == {"Entity legal name": "Example LLC", "Prepared last year?": "Yes", "Owner SSN": og.HIDDEN}
    fin = {q["question"]: q["answer"] for q in v["sections"][1]["questions"]}
    assert fin["Upload bank statements"] == ["Jan.pdf", "document 902"]
    assert fin["Which apply?"] == ["Loans", "Payroll"]
    assert "12-3456789" not in str(v) and "123-45-6789" not in str(v)
    assert v["sections"][2]["questions"][0]["answer"] == "second copy"
    assert v["reviewed"] == 1 and v["status"] == "pending" and v["progress"] == "4 / 6"


def test_unanswered_questions_listed_only_when_asked():
    o = organizer(answers=[])
    assert all(not s["questions"] for s in og.organizer_view(o)["sections"])
    names = [q["question"] for s in og.organizer_view(o, unanswered=True)["sections"] for q in s["questions"]]
    assert "Intro" not in names and "Notes" in names


@pytest.mark.parametrize("flags, status", [
    ({}, "pending"), ({"finished": True}, "submitted"), ({"sealed": True}, "sealed"), ({"archived": True}, "archived"),
])
def test_organizer_status(flags, status):
    assert og.organizer_status(organizer(**flags)) == status


def test_document_ids_only_from_upload_questions():
    assert og.document_ids(organizer()) == [901, 902]


def test_pick_questions():
    o = organizer()
    assert og.pick_questions(o, "financials", None) == [(21, "Financials"), (22, "Financials"), (23, "Financials")]
    assert og.pick_questions(o, None, [12]) == [(12, "Basics")]
    with pytest.raises(ToolError):
        og.pick_questions(o, None, [999])
    with pytest.raises(ToolError):
        og.pick_questions(organizer(answers=[]), None, [12])
    with pytest.raises(ToolError):
        og.pick_questions(o, "Nope", None)


class Fake:
    def __init__(self, monkeypatch, o=None):
        self.o = o or organizer()
        self.writes = []

        async def get_client(s, ref):
            return CLIENT

        async def load_organizer(s, client, oid):
            return self.o

        async def api_write(s, method, path, body=None, params=None):
            self.writes.append((method, path, body))
            if path.endswith("/batch_review_answers"):
                for a in self.o["answers"]:
                    if a["question_id"] in body["question_ids"]:
                        a["is_reviewed"] = body["is_reviewed"]
            if path.endswith("/uncheck_answer"):
                for a in self.o["answers"]:
                    if a["question_id"] == body["question_id"]:
                        a["is_reviewed"] = False
            if path.endswith("/archive"):
                self.o["archived"] = True
            if path.endswith("/restore"):
                self.o["archived"] = False
            return {}

        for name, fn in [("get_client", get_client), ("load_organizer", load_organizer), ("api_write", api_write)]:
            monkeypatch.setattr(og, name, fn)


def test_review_section_sends_the_recorded_batch(monkeypatch):
    f = Fake(monkeypatch)
    r = run(og.organizer_review(None, "EP1", 600, section="Basics"))
    assert f.writes == [("POST", "/api/v1/firm/organizers/600/batch_review_answers",
                         {"client_id": 77, "is_reviewed": True, "question_ids": [12, 13]})]
    assert r["verified"] is True and r["already"] == 1 and r["sends_email"] is False


def test_unreview_unticks_one_at_a_time(monkeypatch):
    f = Fake(monkeypatch)
    r = run(og.organizer_review(None, "EP1", 600, section="Basics", unreview=True))
    assert f.writes == [("POST", "/api/v1/firm/organizers/600/uncheck_answer",
                         {"question_id": 11, "client_id": 77, "section_name": "Basics"})]
    assert r["verified"] is True


def test_review_dry_run_and_nothing_to_do(monkeypatch):
    f = Fake(monkeypatch)
    assert run(og.organizer_review(None, "EP1", 600, question_ids=[12], dry_run=True))["dry_run"] is True
    assert run(og.organizer_review(None, "EP1", 600, question_ids=[11]))["changed"] is False
    assert f.writes == []


def test_archive_and_restore(monkeypatch):
    f = Fake(monkeypatch)
    assert run(og.organizer_archive(None, "EP1", 600))["verified"] is True
    assert f.writes[-1][1] == "/api/v1/clients/77/organizers/600/archive"
    assert run(og.organizer_archive(None, "EP1", 600))["changed"] is False
    assert run(og.organizer_archive(None, "EP1", 600, restore=True))["verified"] is True
    assert f.writes[-1][1] == "/api/v1/clients/77/organizers/600/restore"


# ── checklists ───────────────────────────────────────────────────────────────

CHECKLIST = {"id": 4001, "name": "Individual (1040). 2025", "checklist_type": "1040", "period_kind": "yearly",
             "period_start_date": "2025-01-01", "visible_to_client": False}
TYPES = [{"value": "w2", "label": "W-2"}, {"value": "1099_int", "label": "1099-INT"}]


def items():
    return [
        {"id": 1, "uuid": "u1", "document_type": "w2", "name": "Acme W-2", "rollover_enabled": True, "completed": True,
         "document_id": 901, "document_type_name": "W-2"},
        {"id": 2, "uuid": "u2", "document_type": "1099_int", "name": "", "rollover_enabled": False},
        {"id": 3, "uuid": "u3", "document_type": "unmatched", "name": "client file", "additional": True},
    ]


class FakeChecklist:
    def __init__(self, monkeypatch):
        self.items = items()
        self.writes = []

        async def get_client(s, ref):
            return CLIENT

        async def load_checklist(s, client, cid):
            return dict(CHECKLIST), [dict(i) for i in self.items]

        async def api(s, path, params=None):
            if path.endswith("/document_types"):
                return {"document_types": TYPES}
            return {"items": [dict(i) for i in self.items]}

        async def api_write(s, method, path, body=None, params=None):
            self.writes.append((method, path, body))
            new = []
            for b in body["document_checklist"]["items"]:
                if b.get("_destroy"):
                    continue
                old = next((i for i in self.items if i["uuid"] == b["uuid"]), {})
                new.append({**old, **b})
            new += [i for i in self.items if i["document_type"] == "unmatched"]
            self.items = new
            return {}

        for name, fn in [("get_client", get_client), ("load_checklist", load_checklist), ("api", api),
                         ("api_write", api_write)]:
            monkeypatch.setattr(og, name, fn)


def test_item_view_names_the_file_and_scrubs_comments():
    v = og.item_view({**items()[0], "missing_reason_type": "unknown", "missing_reason_comment": "SSN 123-45-6789"},
                     {901: "W-2 Acme.pdf"})
    assert v["document"] == "W-2 Acme.pdf" and "123-45-6789" not in str(v)


def test_editor_items_leaves_out_unmatched():
    assert [i["uuid"] for i in og.editor_items(items())] == ["u1", "u2"]


def test_item_update_sends_every_item_as_the_editor_does(monkeypatch):
    f = FakeChecklist(monkeypatch)
    r = run(og.checklist_item_update(None, "EP1", 4001, "u2", description="Bank interest", document_type="w-2"))
    body = f.writes[0][2]["document_checklist"]
    assert body["checklist_type"] == "1040" and body["period_start_date"] == "2025-01-01"
    assert body["items"] == [{"uuid": "u1", "document_type": "w2", "name": "Acme W-2", "rollover_enabled": True},
                             {"uuid": "u2", "document_type": "w2", "name": "Bank interest", "rollover_enabled": False}]
    assert r["verified"] is True and r["sends_email"] is False


def test_item_update_refuses_postpone_and_client_items(monkeypatch):
    FakeChecklist(monkeypatch)
    with pytest.raises(ToolError) as e:
        run(og.checklist_item_update(None, "EP1", 4001, "u2", postpone="2027-01-15"))
    assert "portal" in e.value.message
    with pytest.raises(ToolError):
        run(og.checklist_item_update(None, "EP1", 4001, "u3", description="x"))


def test_item_delete_uses_destroy_and_keeps_the_file(monkeypatch):
    f = FakeChecklist(monkeypatch)
    r = run(og.checklist_item_delete(None, "EP1", 4001, "Acme W-2"))
    assert f.writes[0][2]["document_checklist"]["items"][-1] == {"uuid": "u1", "_destroy": True}
    assert r["verified"] is True and "stays" in r["file_kept"]


def test_item_add_makes_a_new_uuid(monkeypatch):
    f = FakeChecklist(monkeypatch)
    r = run(og.checklist_item_add(None, "EP1", 4001, "1099-INT", "Savings"))
    added = f.writes[0][2]["document_checklist"]["items"][-1]
    assert added["document_type"] == "1099_int" and added["name"] == "Savings" and len(added["uuid"]) == 36
    assert r["verified"] is True


def test_find_item_and_doc_type():
    assert og.find_item(items(), "acme w-2")["uuid"] == "u1"
    with pytest.raises(ToolError):
        og.find_item(items(), "nope")
    assert og.doc_type_value(TYPES, "W-2") == "w2"
    with pytest.raises(ToolError):
        og.doc_type_value(TYPES, "W-9")
