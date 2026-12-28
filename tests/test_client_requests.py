"""Client requests: the markdown, the exact Send body, reading requests back, and the send gate.
No browser, no TaxDome."""

import json

import pytest

from taxdome_tool import client_requests as cr
from taxdome_tool.errors import ToolError

SAMPLE = """\
# 2026 tax season: prior-year documents

> Status: text only, for review.
> Account: Test Co (TC1).

## Intro

Hi Sam, please upload the items below.

Thank you!

## 1. First Entity LLC (1065)

- 2025 Form 1065 as filed (required)
- Operating agreement and any amendments
  We need the allocation provisions.
- **Year-end** balance sheet (optional)

## 2. Second Entity LLC (1120-S)

Only if it applies:
- Q: Did the entity change its fiscal year? (required)
1. Shareholder basis schedules
"""


def test_parse_sample():
    plan = cr.parse_request_md(SAMPLE)
    assert plan["name"] == "2026 tax season: prior-year documents"
    assert plan["intro"] == ["Hi Sam, please upload the items below.", "", "Thank you!"]
    kinds = [(i["kind"], i["text"], i["required"], i["hint"]) for i in plan["items"]]
    assert kinds == [
        ("heading", "1. First Entity LLC (1065)", False, ""),
        ("upload", "2025 Form 1065 as filed", True, ""),
        ("upload", "Operating agreement and any amendments", False, "We need the allocation provisions."),
        ("upload", "Year-end balance sheet", False, ""),
        ("heading", "2. Second Entity LLC (1120-S)", False, ""),
        ("text", "Only if it applies:", False, ""),
        ("text_entry", "Did the entity change its fiscal year?", True, ""),
        ("upload", "Shareholder basis schedules", False, ""),
    ]


def test_quoted_notes_never_reach_the_request():
    plan = cr.parse_request_md(SAMPLE)
    every = json.dumps(plan)
    assert "Status" not in every and "TC1" not in every


def test_intro_without_heading_is_the_text_before_the_first_section():
    plan = cr.parse_request_md("# Docs\n\nHi,\n\nplease upload.\n\n## A\n- one\n")
    assert plan["intro"] == ["Hi,", "", "please upload."]
    assert [i["kind"] for i in plan["items"]] == ["heading", "upload"]


def test_hint_from_nested_bullet_and_blank_line_ends_it():
    plan = cr.parse_request_md("# R\n## S\n- item\n  - first part\n  second part\n\n  stray indented text\n")
    assert plan["items"][1]["hint"] == "first part second part"
    assert plan["items"][2] == {"kind": "text", "text": "stray indented text", "required": False, "hint": ""}


@pytest.mark.parametrize("text, why", [
    ("## S\n- item\n", "Title"),
    ("# A\n# B\n## S\n- item\n", "more than one"),
    ("# A\n## Intro\nHi\n## S\nJust words\n", "no items"),
])
def test_not_a_request(text, why):
    with pytest.raises(ToolError) as e:
        cr.parse_request_md(text)
    assert e.value.code == "bad_args" and why in e.value.message


def test_plan_view_counts():
    v = cr.plan_view(cr.parse_request_md(SAMPLE))
    assert v["counts"] == {"headings": 2, "text_blocks": 1, "file_uploads": 4, "text_entries": 1,
                           "required": 2, "optional": 3}
    assert v["items"][2]["hint"] == "We need the allocation provisions."
    assert "required" not in v["items"][0]


def _send_body(plan, **change):
    """The panel's Send body for this plan, as recorded on TC1."""
    qs = []
    for n, it in enumerate(plan["items"]):
        if it["kind"] == "heading":
            text = f'<p><span class="ql-size-large">{it["text"]}</span></p>'
        elif it["kind"] == "text":
            text = "".join(f"<p>{ln}</p>" for ln in it["text"].split("\n"))
        else:
            text = it["text"]
        qs.append({"order": n, "kind": cr.KIND[it["kind"]], "text": text,
                   "settings_attributes": {"required": it["required"], "hint": it["hint"]},
                   "fields_attributes": [{"order": 0}]})
    intro = "".join(f"<p>{ln}</p>" if ln else "<p><br></p>" for ln in plan["intro"])
    body = {"name": plan["name"], "description": intro, "auth_required": False, "questions_attributes": qs}
    body.update(change)
    return body


def test_compare_matches_an_unchanged_send():
    plan = cr.parse_request_md(SAMPLE)
    b = _send_body(plan)
    assert cr.compare(plan, b["name"], b["description"], b["questions_attributes"]) == []


def test_compare_reports_edits_made_in_the_panel():
    plan = cr.parse_request_md(SAMPLE)
    b = _send_body(plan)
    b["questions_attributes"][2]["settings_attributes"]["required"] = True
    b["questions_attributes"][3]["text"] = "Year-end balance sheet and P&L"
    del b["questions_attributes"][-1]
    diffs = cr.compare(plan, "Other name", b["description"], b["questions_attributes"])
    assert "request name: '2026 tax season: prior-year documents' became 'Other name'" in diffs
    assert any(d.startswith("item 3 required") for d in diffs)
    assert any(d.startswith("item 4 text") for d in diffs)
    assert "8 items planned, 7 in the request" in diffs


def test_read_back_uses_settings_not_settings_attributes():
    plan = cr.parse_request_md(SAMPLE)
    b = _send_body(plan)
    back = {"name": b["name"], "description": b["description"],
            "questions": [{**{k: v for k, v in q.items() if k != "settings_attributes"},
                           "settings": q["settings_attributes"]} for q in b["questions_attributes"]]}
    assert cr.read_back_matches(b, back)
    back["questions"][1]["settings"] = {"required": False, "hint": ""}
    assert not cr.read_back_matches(b, back)
    assert not cr.read_back_matches(b, None)


GOLDEN_MD = """\
# ZZ test request

## Intro
Hi Sam,

Thanks,
Alex

## 1. Test Entity LLC (1065)
- Item A (required)
  hint text
- Item B
## 2. Second Entity LLC (1120-S)
- Item C (required)
- Q: Test question requiring an open ended response. (required)
"""

# What TaxDome's own Send sent for this request on TC1 (Dec 9 2026), intro shortened.
GOLDEN_BODY = {"data_request": {
    "description": "<p>Hi Sam,</p><p><br></p><p>Thanks,</p><p>Alex</p>",
    "auth_required": False,
    "name": "ZZ test request",
    "questions_attributes": [
        {"order": 0, "kind": "rich_text_block", "text": '<p><span class="ql-size-large">1. Test Entity LLC (1065)</span></p>',
         "settings_attributes": {"required": False, "hint": ""}, "fields_attributes": [{"order": 0}]},
        {"order": 1, "kind": "document", "text": "Item A", "settings_attributes": {"required": True, "hint": "hint text"},
         "fields_attributes": [{"order": 0}]},
        {"order": 2, "kind": "document", "text": "Item B", "settings_attributes": {"required": False, "hint": ""},
         "fields_attributes": [{"order": 0}]},
        {"order": 3, "kind": "rich_text_block",
         "text": '<p><span class="ql-size-large">2. Second Entity LLC (1120-S)</span></p>',
         "settings_attributes": {"required": False, "hint": ""}, "fields_attributes": [{"order": 0}]},
        {"order": 4, "kind": "document", "text": "Item C", "settings_attributes": {"required": True, "hint": ""},
         "fields_attributes": [{"order": 0}]},
        {"order": 5, "kind": "free_entry", "text": "Test question requiring an open ended response.",
         "settings_attributes": {"required": True, "hint": ""}, "fields_attributes": [{"order": 0}]},
    ],
    "reminder_attributes": {"repeat_count": 3, "repeat_delay_days": 2},
    "stage_client_ids": [],
    "pipeline_job_links_trigger_kind": None,
    "save_data_request_template": False,
}}


def test_send_body_is_exactly_what_taxdomes_send_sent():
    plan = cr.parse_request_md(GOLDEN_MD)
    assert cr.send_body(plan, require_login=False, reminders=cr.parse_reminders(None)) == GOLDEN_BODY


def test_send_body_escapes_html_in_blocks_but_not_in_questions():
    plan = cr.parse_request_md("# R\nQ&A <now>\n## P&L\n- P&L <2025>\n")
    body = cr.send_body(plan, True, None)["data_request"]
    assert body["description"] == "<p>Q&amp;A &lt;now&gt;</p>"
    assert body["questions_attributes"][0]["text"] == '<p><span class="ql-size-large">P&amp;L</span></p>'
    assert body["questions_attributes"][1]["text"] == "P&L <2025>"
    assert body["auth_required"] is True and "reminder_attributes" not in body


@pytest.mark.parametrize("value, want", [(None, (2, 3)), ("", (2, 3)), ("off", None), ("4,1", (4, 1)), (" 1 , 5 ", (1, 5))])
def test_reminders(value, want):
    assert cr.parse_reminders(value) == want


@pytest.mark.parametrize("value", ["3", "0,2", "a,b", "3,2,1"])
def test_bad_reminders(value):
    with pytest.raises(ToolError):
        cr.parse_reminders(value)


def test_reminder_matches():
    r = {"repeat_count": 3, "repeat_delay_days": 2, "next_start_at": "2026-12-11T10:12:05-05:00"}
    assert cr.reminder_matches(r, (2, 3)) and not cr.reminder_matches(r, (3, 2))
    assert cr.reminder_matches(None, None) and not cr.reminder_matches(r, None) and not cr.reminder_matches(None, (2, 3))
    assert cr.reminder_view(r) == {"every_days": 2, "count": 3, "next_at": "2026-12-11T10:12:05-05:00"}


def _as_taxdome(body: dict, answers: dict | None = None) -> dict:
    """A sent body in the shape TaxDome lists it: questions with ids, settings and fields."""
    d = body["data_request"]
    qs = []
    for n, q in enumerate(d["questions_attributes"]):
        fields = [{"id": 900 + n, "text_answer": None, "field_documents": []}]
        if answers and n in answers:
            fields = [{"id": 900 + n, **answers[n]}]
        qs.append({"id": 100 + n, "order": q["order"], "kind": q["kind"], "text": q["text"],
                   "settings": q["settings_attributes"], "fields": fields})
    return {"id": 810001, "name": d["name"], "description": d["description"], "state": "in_progress",
            "auth_required": d["auth_required"], "questions_count": 6, "completed_questions_count": 1,
            "reminder": {"repeat_count": 3, "repeat_delay_days": 2}, "questions": qs}


def test_markdown_round_trips_through_the_parser():
    plan = cr.parse_request_md(GOLDEN_MD)
    r = _as_taxdome(cr.send_body(plan, False, (2, 3)))
    md = cr.request_markdown(r)
    assert cr.parse_request_md(md) == plan
    assert cr.compare(plan, r["name"], r["description"], r["questions"]) == []


def test_items_show_uploads_but_never_text_answers():
    plan = cr.parse_request_md(GOLDEN_MD)
    r = _as_taxdome(cr.send_body(plan, False, (2, 3)), answers={
        1: {"field_documents": [{"document": {"name": "a.pdf"}}]},
        5: {"text_answer": "SSN 123-45-6789", "field_documents": []},
    })
    items = cr.request_items(r)
    assert items[1]["answered"] and items[1]["files"] == ["a.pdf"]
    assert items[5]["answered"] and "123-45" not in json.dumps(items)
    assert not items[2]["answered"] and items[0]["large"] is True
    s = cr.request_summary(r)
    assert s["progress"] == "1/6" and s["reminders"] == {"every_days": 2, "count": 3} and s["require_login"] is False


def test_cli_parses_request_commands():
    from taxdome_tool.cli import build_parser

    a = build_parser().parse_args(["request-send", "TC1", "/tmp/r.md", "--reminders", "off", "--dry-run"])
    assert (a.client, a.file, a.reminders, a.dry_run, a.require_login, a.allow_duplicate) == \
        ("TC1", "/tmp/r.md", "off", True, False, False)
    assert build_parser().parse_args(["request-show", "TC1", "810001"]).id == "810001"


def test_server_gates_request_send():
    pytest.importorskip("mcp")
    from taxdome_tool.cli import build_parser
    from taxdome_tool.server import build_argv, request_refusal

    argv = build_argv("request-send", "TC1", "/tmp/r.md", require_login=False, reminders=None,
                      allow_duplicate=False, dry_run=True)
    a = build_parser().parse_args(argv)
    assert (a.client, a.file, a.dry_run, a.reminders) == ("TC1", "/tmp/r.md", True, None)
    assert request_refusal("r.md", True, False)["error"] == "bad_args"
    assert request_refusal("/tmp/r.md", False, False)["error"] == "confirmation_required"
    assert request_refusal("/tmp/r.md", False, True) is None
    assert request_refusal("/tmp/r.md", True, False) is None


# ── request-edit ─────────────────────────────────────────────────────────────


def _sent(md: str = GOLDEN_MD, **over) -> dict:
    """A request as TaxDome lists it after a send, with question, settings and field ids."""
    r = _as_taxdome(cr.send_body(cr.parse_request_md(md), False, (2, 3)))
    for q in r["questions"]:
        q["settings"] = {"id": 5000 + q["id"], **q["settings"]}
    r["state"] = "pending"
    r.update(over)
    return r


def _qs(body):
    return body["data_request"]["questions_attributes"]


def test_edit_with_nothing_changed_changes_nothing():
    r = _sent()
    body, changes, removed = cr.edit_body(r, cr.parse_request_md(cr.request_markdown(r)))
    assert changes == [] and removed == []
    assert [q["id"] for q in _qs(body)] == [100, 101, 102, 103, 104, 105]
    assert _qs(body)[1]["settings_attributes"] == {"id": 5101, "required": True, "hint": "hint text"}
    assert _qs(body)[1]["fields_attributes"] == [{"id": 901}]
    assert body["data_request"]["reminder_attributes"] == {"repeat_count": 3, "repeat_delay_days": 2}
    assert body["data_request"]["description"] == r["description"]
    assert "state" not in body["data_request"]


def test_edit_changes_text_required_and_hint_in_place():
    r = _sent()
    md = cr.request_markdown(r).replace("- Item A (required)\n  hint text", "- Item A, all pages\n  new hint") \
        .replace("- Item B", "- Item B (required)")
    body, changes, _ = cr.edit_body(r, cr.parse_request_md(md))
    a, b = _qs(body)[1], _qs(body)[2]
    assert (a["id"], a["text"], a["settings_attributes"]) == \
        (101, "Item A, all pages", {"id": 5101, "required": False, "hint": "new hint"})
    assert (b["id"], b["settings_attributes"]["required"]) == (102, True)
    assert changes == ["item 2 file upload 'Item A': text 'Item A' -> 'Item A, all pages'; required off; hint 'new hint'",
                       "item 3 file upload 'Item B': required on"]


def test_edit_adds_removes_and_reorders():
    r = _sent()
    md = cr.request_markdown(r)
    md = md[:md.index("## 1.")] + """## 1. Test Entity LLC (1065)

## 2. Second Entity LLC (1120-S)

- Item C (required)
- Item D (required)
- Item A (required)
  hint text
- Q: Test question requiring an open ended response. (required)
"""
    plan = cr.parse_request_md(md)
    assert [i["text"] for i in plan["items"] if i["kind"] == "upload"] == ["Item C", "Item D", "Item A"]
    body, changes, removed = cr.edit_body(r, plan)
    qs = _qs(body)
    assert {"id": 102, "_destroy": True} in qs and [o["id"] for o in removed] == [102]
    kept = [q for q in qs if not q.get("_destroy")]
    assert [(q.get("id"), q["text"]) for q in kept if q["kind"] == "document"] == \
        [(104, "Item C"), (None, "Item D"), (101, "Item A")]
    assert [q["order"] for q in kept] == list(range(len(kept)))
    assert "fields_attributes" in kept[3] and kept[3]["fields_attributes"] == [{"order": 0}]
    assert "remove file upload 'Item B'" in changes and "items reordered" in changes
    assert any(c.startswith("add file upload 'Item D'") for c in changes)


def test_edit_flags_removing_an_answered_item():
    r = _sent()
    r["questions"][2]["fields"] = [{"id": 902, "field_documents": [{"document": {"name": "b.pdf"}}]}]
    _, changes, removed = cr.edit_body(r, cr.parse_request_md(cr.request_markdown(r).replace("- Item B\n", "")))
    assert removed[0]["answered"] and removed[0]["files"] == ["b.pdf"]
    assert changes == ["remove file upload 'Item B' (it has answers)"]


def test_edit_keeps_formatting_of_unchanged_blocks_and_intro():
    r = _sent()
    r["questions"][0]["text"] = '<p><span class="ql-size-large"><strong>1. Test Entity LLC (1065)</strong></span></p>'
    r["description"] = "<p><strong>Hi</strong> Sam,</p><p><br></p><p>Thanks,</p><p>Alex</p>"
    md = cr.request_markdown(r)
    body, changes, _ = cr.edit_body(r, cr.parse_request_md(md.replace("- Item B", "- Item B2")))
    assert _qs(body)[0]["text"] == r["questions"][0]["text"]
    assert body["data_request"]["description"] == r["description"]
    body, changes, _ = cr.edit_body(r, cr.parse_request_md(md.replace("Thanks,", "Thank you,")))
    assert body["data_request"]["description"].startswith("<p>Hi Sam,</p>") and changes == ["intro rewritten"]


def test_edit_reminders_and_login():
    r = _sent()
    plan = cr.parse_request_md(cr.request_markdown(r))
    body, changes, _ = cr.edit_body(r, plan, reminders=None)
    assert body["data_request"]["reminder_attributes"] == {"_destroy": True} and changes == ["reminders off"]
    body, changes, _ = cr.edit_body(r, plan, require_login=True, reminders=(3, 1))
    assert body["data_request"]["reminder_attributes"] == {"repeat_count": 1, "repeat_delay_days": 3}
    assert body["data_request"]["auth_required"] is True
    assert changes == ["require login on", "reminders {'every_days': 2, 'count': 3} -> every 3 days, 1 times"]
    r2 = _sent(reminder=None)
    body, changes, _ = cr.edit_body(r2, plan)
    assert "reminder_attributes" not in body["data_request"] and changes == []
    body, changes, _ = cr.edit_body(r2, plan, reminders=(2, 3))
    assert changes == ["reminders off -> every 2 days, 3 times"]


def test_edit_refuses_items_the_tool_cant_rebuild():
    r = _sent()
    r["questions"].append({"id": 200, "order": 6, "kind": "radio_buttons", "text": "Pick one", "settings": {}, "fields": []})
    with pytest.raises(ToolError) as e:
        cr.edit_body(r, cr.parse_request_md(GOLDEN_MD))
    assert e.value.code == "refused"
    md = cr.request_markdown(r)
    assert "- [radio_buttons] Pick one" in md
    with pytest.raises(ToolError):
        cr.parse_request_md(md)


def test_a_retyped_item_is_replaced_not_reused():
    r = _sent()
    md = cr.request_markdown(r).replace("- Item B", "- Q: Item B")
    body, changes, removed = cr.edit_body(r, cr.parse_request_md(md))
    assert [o["id"] for o in removed] == [102]
    assert any(q.get("kind") == "free_entry" and q["text"] == "Item B" and "id" not in q for q in _qs(body))


def test_cli_and_server_take_request_edit():
    pytest.importorskip("mcp")
    from taxdome_tool.cli import build_parser
    from taxdome_tool.server import build_argv, request_refusal

    argv = build_argv("request-edit", "TC1", "810001", "/tmp/r.md", require_login="off", reminders=None,
                      drop_answered=False, dry_run=True)
    a = build_parser().parse_args(argv)
    assert (a.client, a.id, a.file, a.require_login, a.reminders, a.dry_run) == \
        ("TC1", "810001", "/tmp/r.md", "off", None, True)
    assert request_refusal("/tmp/r.md", False, False, action="edit")["error"] == "confirmation_required"


def test_edit_moving_a_later_item_to_the_top_of_a_section():
    r = _sent()
    md = cr.request_markdown(r)
    md = md[:md.index("## 1.")] + """## 1. Test Entity LLC (1065)

- Q: Test question requiring an open ended response. (required)
- Item A, every page
- Item B (required)

## 2. Second Entity LLC (1120-S)

Upload these once the year is closed.
- Item D (required)
"""
    body, changes, removed = cr.edit_body(r, cr.parse_request_md(md), reminders=None)
    assert next(q for q in _qs(body) if q.get("id") == 101)["text"] == "Item A, every page"
    kept = [q for q in _qs(body) if not q.get("_destroy")]
    assert [(q.get("id"), q["kind"]) for q in kept] == [
        (100, "rich_text_block"), (105, "free_entry"), (101, "document"), (102, "document"),
        (103, "rich_text_block"), (None, "rich_text_block"), (104, "document")]
    assert removed == [] and kept[-1]["text"] == "Item D"
    assert "items reordered" in changes and "reminders off" in changes


def test_a_moved_and_reworded_item_is_a_removal_and_an_addition():
    r = _sent()
    md = cr.request_markdown(r)
    md = md[:md.index("## 1.")] + """## 1. Test Entity LLC (1065)

- Item B

## 2. Second Entity LLC (1120-S)

- Item C (required)
- Item A, all pages (required)
  hint text
- Q: Test question requiring an open ended response. (required)
"""
    body, changes, removed = cr.edit_body(r, cr.parse_request_md(md))
    assert [o["id"] for o in removed] == [101]
    assert [q.get("id") for q in _qs(body) if not q.get("_destroy")] == [100, 102, 103, 104, None, 105]
    assert [q["id"] for q in _qs(body) if q.get("_destroy")] == [101]
    assert "remove file upload 'Item A'" in changes


def test_a_new_item_in_place_of_a_removed_one_reads_as_an_edit():
    r = _sent()
    md = cr.request_markdown(r).replace("- Item B", "- Bank statements")
    body, changes, removed = cr.edit_body(r, cr.parse_request_md(md))
    assert removed == [] and _qs(body)[2]["id"] == 102
    assert changes == ["item 3 file upload 'Item B': text 'Item B' -> 'Bank statements'"]
    r["questions"][2]["fields"] = [{"id": 902, "field_documents": [{"document": {"name": "b.pdf"}}]}]
    _, changes, _ = cr.edit_body(r, cr.parse_request_md(md))
    assert changes == ["item 3 file upload 'Item B': text 'Item B' -> 'Bank statements'; "
                       "already answered: files b.pdf stay with it"]
