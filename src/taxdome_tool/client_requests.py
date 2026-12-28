"""Custom client requests ("Requests" tab): list, show, send, built from a markdown file.

The user approves a request in chat; the tool then sends it exactly as the New client request
panel's Send does. TaxDome has no draft for a request: Send creates it (state "pending") and
emails the client's contacts who have portal Login and Notify on, in one step.

The calls, as the web app makes them (recorded on TC1, Dec 9 2026):
  POST /api/v1/clients/<id>/data_requests          the panel's Send
       {"data_request": {"description" (intro HTML), "auth_required", "name",
         "questions_attributes": [{"order", "kind", "text",
                                   "settings_attributes": {"required", "hint"},
                                   "fields_attributes": [{"order": 0}]}],
         "reminder_attributes": {"repeat_count", "repeat_delay_days"}, "stage_client_ids": [],
         "pipeline_job_links_trigger_kind": null, "save_data_request_template": false}}
       kinds: rich_text_block (Text block, HTML), document (File upload), free_entry (Text entry).
       A heading is a Text block in large type: <p><span class="ql-size-large">...</span></p>.
       Answers with the request (state "pending") and its reminder.
  PATCH /api/v1/clients/<id>/data_requests/<request id>         an edit's Save
  DELETE /api/v1/clients/<id>/data_requests/<request id>        the row menu's Delete (no body; 204),
      recorded on TC1 Dec 17 2026. It emails no one.
       {"data_request": {"description", "auth_required", "name", "reminder_attributes",
         "questions_attributes": [every item, each kept one with its "id", its settings' "id" and
                                  its fields' ids; a new one without ids, as in a send]}}
       Recorded on TC1 (Dec 9 2026). An edit emails no one (confirmed Dec 9 2026). Removing an item sends {"id", "_destroy": true}; turning
       reminders off sends {"_destroy": true}: both Rails conventions, checked on TC1 by reading
       the request back. The web app also sends the current "state" and "stage_client_ids"; the
       tool leaves both out so an edit never touches either.
  GET  /api/v1/clients/<id>/data_requests?q[state_in][]=pending&...&includes[]=questions&...
       the client's requests with their questions, uploads and reminder (LIST_INCLUDES).

The markdown (parse_request_md):
  # Request name                       the title the client sees
  > note                               notes for yourself; never put in the request
  ## Intro                             plain-text intro: each line a line, a blank line a blank line
  ## 1. Entity LLC (1065)              a heading: a Text block in large type
  Plain text                           a Text block in normal type
  - Item                               a File upload, Required off
  - Item (required)                    Required on
    indented line                      that item's hint
  - Q: question                        a Text entry (open-ended answer)

Defaults: Require login off; reminders every 2 days, 3 times.
"""

from __future__ import annotations

import html as html_lib
import re
from difflib import SequenceMatcher
from pathlib import Path

from .browser import Session
from .errors import BAD_ARGS, NOT_FOUND, REFUSED, TIMEOUT, ToolError
from .portal import api, api_write, get_client
from .proposals import html_to_text

KIND = {"heading": "rich_text_block", "text": "rich_text_block", "upload": "document", "text_entry": "free_entry"}
KIND_LABEL = {"heading": "heading (large text block)", "text": "text block", "upload": "file upload",
              "text_entry": "text entry"}
DEFAULT_REMINDERS = (2, 3)  # every 2 days, 3 times
EDITABLE_KINDS = {"rich_text_block", "document", "free_entry"}
TD_LABEL = {"rich_text_block": "text block", "document": "file upload", "free_entry": "text entry"}
ACTIVE_STATES = ["pending", "in_progress", "completed"]
LIST_INCLUDES = ["questions", "fields", "settings", "field_documents", "questions_count",
                 "completed_questions_count", "reminder", "policy"]


# ── the markdown (pure, unit-tested) ─────────────────────────────────────────

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET_RE = re.compile(r"^(?:[-*+]|\d+[.)])\s+(.*)$")
_MARK_RE = re.compile(r"\s*\((required|optional)\)\s*$", re.I)
_QUESTION_RE = re.compile(r"^(?:Q|Question)\s*:\s*(.*)$", re.I)
_INTRO_NAMES = {"intro", "introduction"}


def plain(text: str) -> str:
    """Markdown emphasis and code marks taken off: the panel's fields are plain text."""
    t = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", text or "")
    t = re.sub(r"(\*\*|__|`)", "", t)
    t = re.sub(r"(?<![\w*])\*(?!\s)([^*]+?)(?<!\s)\*(?![\w*])", r"\1", t)
    return re.sub(r"\s+", " ", t).strip()


def _tidy_lines(lines: list[str]) -> list[str]:
    """Blank lines at either end dropped, and a run of blank lines kept as one."""
    out: list[str] = []
    for ln in lines:
        if not ln and (not out or not out[-1]):
            continue
        out.append(ln)
    while out and not out[-1]:
        out.pop()
    return out


def parse_request_md(text: str) -> dict:
    """{"name", "intro": [lines], "items": [{"kind", "text", "required", "hint"}]} from the markdown.
    kinds: heading, text, upload, text_entry. Raises bad_args when it isn't a request."""
    name = None
    intro: list[str] = []
    items: list[dict] = []
    para: list[str] = []
    section = "pre"  # pre (before any ##), intro, body
    last_q: dict | None = None
    in_comment = False

    def flush():
        if para:
            items.append({"kind": "text", "text": "\n".join(para), "required": False, "hint": ""})
            para.clear()

    for raw in (text or "").splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if in_comment or stripped.startswith("<!--"):
            in_comment = "-->" not in stripped
            continue
        if stripped.startswith(">"):
            continue  # a note, not part of the request
        indented = bool(line) and line[0] in " \t"
        h = None if indented else _HEADING_RE.match(stripped)
        if h:
            flush()
            last_q = None
            level, title = len(h.group(1)), plain(h.group(2))
            if level == 1:
                if name is not None:
                    raise ToolError(BAD_ARGS, f"the file has more than one '# ' title ('{name}', '{title}'); "
                                              "the single # line is the request name")
                name = title
            elif title.lower().rstrip(":") in _INTRO_NAMES and not items:
                section = "intro"
            else:
                section = "body"
                items.append({"kind": "heading", "text": title, "required": False, "hint": ""})
            continue
        if section in ("pre", "intro"):
            intro.append(stripped)
            continue
        if not stripped:
            flush()
            last_q = None
            continue
        b = _BULLET_RE.match(stripped)
        if indented and last_q is not None:
            extra = plain(b.group(1) if b else stripped)
            last_q["hint"] = f"{last_q['hint']} {extra}".strip()
            continue
        if b:
            flush()
            body = b.group(1).strip()
            required = False
            m = _MARK_RE.search(body)
            if m:
                required = m.group(1).lower() == "required"
                body = body[: m.start()]
            other = re.match(r"^\[([a-z_]+)\]\s", body.strip())
            if other:
                raise ToolError(BAD_ARGS, f"'{stripped}': a {other.group(1)} item can't be sent or edited by the tool; "
                                          "only file uploads, text entries and text blocks")
            q = _QUESTION_RE.match(body.strip())
            last_q = {"kind": "text_entry" if q else "upload", "text": plain(q.group(1) if q else body),
                      "required": required, "hint": ""}
            if not last_q["text"]:
                raise ToolError(BAD_ARGS, f"an item has no text: {stripped!r}")
            items.append(last_q)
            continue
        last_q = None
        para.append(plain(stripped))
    flush()

    if not name:
        raise ToolError(BAD_ARGS, "the file needs a '# Title' line: it becomes the request name")
    if not any(i["kind"] in ("upload", "text_entry") for i in items):
        raise ToolError(BAD_ARGS, "the file has no items: each '- ' line under a '## ' heading becomes a File upload")
    return {"name": name, "intro": _tidy_lines(intro), "items": items}


def plan_view(plan: dict) -> dict:
    """What the panel will hold, numbered as the client sees it."""
    items = []
    for n, it in enumerate(plan["items"], 1):
        row = {"n": n, "type": KIND_LABEL[it["kind"]], "text": it["text"]}
        if it["kind"] in ("upload", "text_entry"):
            row["required"] = it["required"]
            if it["hint"]:
                row["hint"] = it["hint"]
        items.append(row)
    qs = [i for i in plan["items"] if i["kind"] in ("upload", "text_entry")]
    return {
        "name": plan["name"],
        "intro": "\n".join(plan["intro"]),
        "items": items,
        "counts": {
            "headings": sum(i["kind"] == "heading" for i in plan["items"]),
            "text_blocks": sum(i["kind"] == "text" for i in plan["items"]),
            "file_uploads": sum(i["kind"] == "upload" for i in plan["items"]),
            "text_entries": sum(i["kind"] == "text_entry" for i in plan["items"]),
            "required": sum(i["required"] for i in qs),
            "optional": sum(not i["required"] for i in qs),
        },
    }


# ── comparing what was sent with the plan (pure, unit-tested) ────────────────


def normal_lines(text: str) -> str:
    return "\n".join(_tidy_lines([re.sub(r"\s+", " ", ln).strip() for ln in (text or "").splitlines()]))


def expected_questions(plan: dict) -> list[dict]:
    return [{"kind": KIND[i["kind"]], "text": normal_lines(i["text"]), "required": bool(i["required"]),
             "hint": i["hint"].strip()} for i in plan["items"]]


def sent_questions(questions: list[dict]) -> list[dict]:
    """TaxDome's questions (the Send body's questions_attributes or a read-back's questions),
    in order and in the same shape as expected_questions."""
    out = []
    for q in sorted(questions or [], key=lambda q: q.get("order") or 0):
        s = q.get("settings_attributes") or q.get("settings") or {}
        text = q.get("text") or ""
        rich = q.get("kind") == "rich_text_block"
        out.append({"kind": q.get("kind"), "text": normal_lines(html_to_text(text) if rich else text),
                    "required": bool(s.get("required")) and not rich, "hint": (s.get("hint") or "").strip()})
    return out


def compare(plan: dict, name: str | None, description: str | None, questions: list[dict]) -> list[str]:
    """Every difference between the plan and a request, in words. Empty when they match."""
    diffs = []
    if (name or "").strip() != plan["name"]:
        diffs.append(f"request name: '{plan['name']}' became '{name}'")
    if normal_lines(html_to_text(description)) != normal_lines("\n".join(plan["intro"])):
        diffs.append("intro text differs")
    want, got = expected_questions(plan), sent_questions(questions)
    if len(want) != len(got):
        diffs.append(f"{len(want)} items planned, {len(got)} in the request")
    for n, (w, g) in enumerate(zip(want, got), 1):
        for key in ("kind", "text", "required", "hint"):
            if w[key] != g[key]:
                diffs.append(f"item {n} {key}: {w[key]!r} became {g[key]!r}")
    return diffs


def read_back_matches(body: dict, back: dict | None) -> bool:
    """The request TaxDome holds is the one Send sent: same name, intro and items."""
    if not back:
        return False
    return ((back.get("name") or "").strip() == (body.get("name") or "").strip()
            and normal_lines(html_to_text(back.get("description"))) == normal_lines(html_to_text(body.get("description")))
            and sent_questions(back.get("questions")) == sent_questions(body.get("questions_attributes")))


# ── what Send sends (pure, unit-tested) ──────────────────────────────────────


def _p(line: str) -> str:
    return f"<p>{html_lib.escape(line, quote=False)}</p>" if line else "<p><br></p>"


def intro_html(lines: list[str]) -> str:
    return "".join(_p(ln) for ln in lines)


def item_text(it: dict) -> str:
    """The question's text as the panel sends it: HTML for a Text block, plain for a question."""
    if it["kind"] == "heading":
        return f'<p><span class="ql-size-large">{html_lib.escape(it["text"], quote=False)}</span></p>'
    if it["kind"] == "text":
        return "".join(_p(ln) for ln in it["text"].split("\n"))
    return it["text"]


def question_attributes(items: list[dict]) -> list[dict]:
    out = []
    for n, it in enumerate(items):
        block = it["kind"] in ("heading", "text")
        out.append({"order": n, "kind": KIND[it["kind"]], "text": item_text(it),
                    "settings_attributes": {"required": False if block else bool(it["required"]),
                                            "hint": "" if block else it["hint"]},
                    "fields_attributes": [{"order": 0}]})
    return out


def send_body(plan: dict, require_login: bool, reminders: tuple[int, int] | None) -> dict:
    """The body of the panel's Send for this plan (recorded on TC1, Dec 9 2026)."""
    dr = {"description": intro_html(plan["intro"]), "auth_required": bool(require_login), "name": plan["name"],
          "questions_attributes": question_attributes(plan["items"])}
    if reminders:
        dr["reminder_attributes"] = {"repeat_count": reminders[1], "repeat_delay_days": reminders[0]}
    dr.update({"stage_client_ids": [], "pipeline_job_links_trigger_kind": None, "save_data_request_template": False})
    return {"data_request": dr}


def parse_reminders(value: str | None) -> tuple[int, int] | None:
    """None or "" -> the default (every 2 days, 3 times); "off" -> no reminders;
    "DAYS,COUNT" -> (days between reminders, number of reminders)."""
    if value is None or not str(value).strip():
        return DEFAULT_REMINDERS
    if str(value).strip().lower() in ("off", "none", "no", "0"):
        return None
    m = re.fullmatch(r"\s*(\d+)\s*,\s*(\d+)\s*", str(value))
    if not m or int(m.group(1)) < 1 or int(m.group(2)) < 1:
        raise ToolError(BAD_ARGS, f'--reminders needs "DAYS,COUNT" such as "2,3", or "off"; got {value!r}')
    return int(m.group(1)), int(m.group(2))


def reminder_view(r: dict | None) -> dict | str:
    if not r:
        return "off"
    return {"every_days": r.get("repeat_delay_days"), "count": r.get("repeat_count"),
            **({"next_at": r["next_start_at"]} if r.get("next_start_at") else {}),
            **({"sent_so_far": r["perform_count"]} if r.get("perform_count") is not None else {})}


def reminder_matches(r: dict | None, want: tuple[int, int] | None) -> bool:
    if not want:
        return not r
    return bool(r) and r.get("repeat_delay_days") == want[0] and r.get("repeat_count") == want[1]


# ── reading requests back (pure, unit-tested) ────────────────────────────────


def _files(q: dict) -> list[str]:
    return [((fd.get("document") or {}).get("name")) for f in q.get("fields") or []
            for fd in f.get("field_documents") or [] if (fd.get("document") or {}).get("name")]


def _answered(q: dict) -> bool:
    for f in q.get("fields") or []:
        if f.get("field_documents") or f.get("text_answer") not in (None, "") or f.get("date_answer") \
                or f.get("multiple_choice_checked") or f.get("missing_reason_type"):
            return True
    return False


def request_summary(r: dict) -> dict:
    return {
        "id": r.get("id"),
        "name": r.get("name"),
        "state": r.get("state"),
        "progress": (f"{r.get('completed_questions_count')}/{r.get('questions_count')}"
                     if r.get("questions_count") is not None else None),
        "require_login": bool(r.get("auth_required")),
        "reminders": reminder_view(r.get("reminder")),
        "created_at": r.get("created_at"),
        "updated_at": r.get("updated_at"),
    }


def request_items(r: dict) -> list[dict]:
    """Each question in order with its id and whether the client has answered it. Text
    answers are never returned (a request can ask for a TIN); uploads are listed by name."""
    out = []
    for n, q in enumerate(sorted(r.get("questions") or [], key=lambda q: q.get("order") or 0), 1):
        s = q.get("settings") or {}
        kind = q.get("kind")
        row = {"n": n, "id": q.get("id"), "kind": kind}
        if kind == "rich_text_block":
            row["text"] = html_to_text(q.get("text"))
            row["large"] = "ql-size-large" in (q.get("text") or "")
        else:
            row.update({"text": q.get("text"), "required": bool(s.get("required")), "hint": s.get("hint") or "",
                        "answered": _answered(q), "files": _files(q)})
        out.append(row)
    return out


def request_markdown(r: dict) -> str:
    """The request in the markdown request-send reads, so it can be changed and sent back."""
    lines = [f"# {r.get('name') or ''}", "", "## Intro"]
    lines += _tidy_lines([ln.strip() for ln in html_to_text(r.get("description")).splitlines()]) + [""]
    for it in request_items(r):
        kind = it["kind"]
        if kind == "rich_text_block":
            text = normal_lines(it["text"])
            if it["large"] and "\n" not in text:
                lines += ["", f"## {text}", ""]
            else:
                lines += [text, ""]
            continue
        prefix = {"document": "- ", "free_entry": "- Q: "}.get(kind, f"- [{kind}] ")
        lines.append(prefix + (it["text"] or "") + (" (required)" if it["required"] else ""))
        if it["hint"]:
            lines.append("  " + re.sub(r"\s+", " ", it["hint"]).strip())
    return "\n".join(_tidy_lines(lines)) + "\n"


# ── TaxDome calls ────────────────────────────────────────────────────────────


async def client_requests(s: Session, client_id: int) -> list[dict]:
    body = await api(s, f"/api/v1/clients/{client_id}/data_requests",
                     {"q[s][]": "updated_at desc", "q[state_in][]": ACTIVE_STATES, "includes[]": LIST_INCLUDES,
                      "per": 100})
    return body.get("data_requests") or []


async def _who_is_notified(s: Session, client_id: int) -> list[dict]:
    from .accounts import contacts_with_access, load_account

    return [c for c in contacts_with_access(await load_account(s, client_id)) if c["login"] and c["notify"]]


def read_markdown(path: str) -> tuple[Path, dict]:
    p = Path(path).expanduser()
    if not p.is_file():
        raise ToolError(NOT_FOUND, f"no markdown file at {p}")
    return p, parse_request_md(p.read_text(encoding="utf-8"))


async def find_request(s: Session, client: dict, request_id) -> dict:
    if not str(request_id).isdigit():
        raise ToolError(BAD_ARGS, f"request id must be a number (from `taxdome requests`), got {request_id!r}")
    hit = next((r for r in await client_requests(s, client["id"]) if r.get("id") == int(request_id)), None)
    if not hit:
        raise ToolError(NOT_FOUND, f"{client['code']} has no active request {request_id}", client=client["code"])
    return hit


# ── commands ─────────────────────────────────────────────────────────────────


async def requests(s: Session, client_ref: str) -> dict:
    client = await get_client(s, client_ref)
    rows = [request_summary(r) for r in await client_requests(s, client["id"])]
    return {"ok": True, "client": client["code"], "client_name": client["name"], "count": len(rows), "requests": rows}


async def request_show(s: Session, client_ref: str, request_id) -> dict:
    client = await get_client(s, client_ref)
    r = await find_request(s, client, request_id)
    return {"ok": True, "client": client["code"], "client_name": client["name"], "request": request_summary(r),
            "intro": "\n".join(_tidy_lines([ln.strip() for ln in html_to_text(r.get("description")).splitlines()])),
            "items": request_items(r), "markdown": request_markdown(r)}


async def request_send(s: Session, client_ref: str, md_path: str, require_login: bool = False,
                       reminders: str | None = None, allow_duplicate: bool = False, dry_run: bool = False) -> dict:
    """Send a request built from the markdown, as the panel's Send does. Emails the client."""
    path, plan = read_markdown(md_path)
    remind = parse_reminders(reminders)
    body = send_body(plan, require_login, remind)
    client = await get_client(s, client_ref)
    cid = client["id"]
    same_name = [request_summary(r) for r in await client_requests(s, cid) if (r.get("name") or "").strip() == plan["name"]]
    notified = await _who_is_notified(s, cid)
    view = plan_view(plan)
    goes_out = {"name": plan["name"], "to": notified, "intro": view["intro"], "items": view["items"],
                "counts": view["counts"], "require_login": bool(require_login),
                "reminders": {"every_days": remind[0], "count": remind[1]} if remind else "off"}
    result = {"ok": True, "client": client["code"], "client_name": client["name"], "file": str(path),
              "sends_email": bool(notified), "recipients": [c["email"] for c in notified]}
    warnings = []
    if not notified:
        warnings.append("no contact on this account has portal Login and Notify on: the request will be created "
                        "but nobody is emailed")
    if same_name and not allow_duplicate:
        msg = (f"{client['code']} already has a request named '{plan['name']}': "
               + ", ".join(f"{r['id']} ({r['state']})" for r in same_name)
               + ". Change it with request-edit, or pass allow_duplicate to send a second one.")
        if not dry_run:
            raise ToolError(REFUSED, msg, existing=same_name)
        warnings.append(msg)
    if dry_run:
        return {**result, "dry_run": True, "would_send": goes_out, **({"warnings": warnings} if warnings else {}),
                "message": f"dry run: nothing sent. Sending emails {len(notified)} contact(s)"}

    try:
        answer = await api_write(s, "POST", f"/api/v1/clients/{cid}/data_requests", body)
    except ToolError as e:
        if e.code == TIMEOUT:
            e.message += (". TaxDome may have created it anyway: run `taxdome requests` before sending again "
                          "(a second send with the same name is refused)")
        raise
    dr = answer.get("data_request") or answer
    rid = dr.get("id")
    back = next((r for r in await client_requests(s, cid) if r.get("id") == rid), None)
    diffs = compare(plan, (back or {}).get("name"), (back or {}).get("description"), (back or {}).get("questions")) \
        if back else ["the request isn't in the client's list"]
    if back and bool(back.get("auth_required")) != bool(require_login):
        diffs.append(f"require login is {bool(back.get('auth_required'))}")
    reminder = (back or {}).get("reminder", dr.get("reminder"))
    if not reminder_matches(reminder, remind):
        diffs.append(f"reminders are {reminder_view(reminder)}")
    return {**result, "sent": True, "request_id": rid, "state": (back or dr).get("state"), "to": notified,
            "name": plan["name"], "counts": view["counts"], "require_login": bool(require_login),
            "reminders": reminder_view(reminder), "verified": not diffs,
            **({"differences": diffs} if diffs else {}), **({"warnings": warnings} if warnings else {})}


# ── editing (pure, unit-tested) ──────────────────────────────────────────────


def current_items(r: dict) -> list[dict]:
    """The request's questions in order, with everything an edit must send back."""
    out = []
    for q in sorted(r.get("questions") or [], key=lambda q: q.get("order") or 0):
        s = q.get("settings") or {}
        block = q.get("kind") == "rich_text_block"
        out.append({
            "id": q.get("id"), "kind": q.get("kind"), "html": q.get("text") or "",
            "text": normal_lines(html_to_text(q.get("text")) if block else (q.get("text") or "")),
            "large": block and "ql-size-large" in (q.get("text") or ""),
            "required": bool(s.get("required")) and not block, "hint": (s.get("hint") or "").strip(),
            "settings_id": s.get("id"),
            "fields": [{k: f[k] for k in ("id", "order", "document_checklist_item_id") if k in f}
                       for f in sorted(q.get("fields") or [], key=lambda f: f.get("order") or 0)],
            "answered": _answered(q), "files": _files(q),
        })
    return out


def _old_key(o: dict) -> tuple:
    return (o["kind"], o["large"], o["text"])


def _new_key(n: dict) -> tuple:
    return (KIND[n["kind"]], n["kind"] == "heading", normal_lines(n["text"]))


def _label(kind: str, text: str) -> str:
    short = text if len(text) <= 60 else text[:57] + "..."
    return f"{TD_LABEL.get(kind, kind)} '{short}'"


def _similar(a: str, b: str) -> float:
    return SequenceMatcher(a=a.lower(), b=b.lower(), autojunk=False).ratio()


def pair_items(old: list[dict], new: list[dict]) -> list[tuple[dict | None, dict | None]]:
    """Match the request's items to the file's, in the file's order. (old, new) keeps old's id,
    and with it the client's uploads and answers; (old, None) removes it; (None, new) adds one.
    Unchanged items match exactly. Within a stretch that changed, each new item takes the old
    item of the same type with the closest wording (an edit in place). An item moved elsewhere
    keeps its id only if its wording is unchanged: moved and reworded is a removal and an
    addition, so answers are never carried to an item that merely looks alike."""
    sm = SequenceMatcher(a=[_old_key(o) for o in old], b=[_new_key(n) for n in new], autojunk=False)
    pairs: list[tuple] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        o, n = old[i1:i2], new[j1:j2]
        if tag == "equal":
            pairs += list(zip(o, n))
            continue
        free = list(o)
        for y in n:
            same = [x for x in free if x["kind"] == KIND[y["kind"]]]
            x = max(same, key=lambda x: _similar(x["text"], normal_lines(y["text"])), default=None)
            if x is not None:
                free.remove(x)
            pairs.append((x, y))
        pairs += [(x, None) for x in free]

    def merge(match) -> None:
        for i, (o, n) in enumerate(pairs):
            if o is None and n is not None:
                j = next((j for j, (x, y) in enumerate(pairs) if y is None and x is not None and match(x, n)), None)
                if j is not None:
                    pairs[i], pairs[j] = (pairs[j][0], n), (None, None)

    merge(lambda x, n: _old_key(x) == _new_key(n))
    return [p for p in pairs if p != (None, None)]


def edit_body(r: dict, plan: dict, require_login: bool | None = None,
              reminders: tuple[int, int] | None | str = "keep") -> tuple[dict, list[str], list[dict]]:
    """The PATCH body that makes request r match the plan, the changes in words, and the
    items it removes. Unchanged blocks and an unchanged intro go back exactly as TaxDome has
    them, so formatting added in TaxDome survives."""
    odd = [q for q in r.get("questions") or [] if q.get("kind") not in EDITABLE_KINDS]
    if odd:
        raise ToolError(REFUSED, "this request has items the tool can't edit ("
                        + ", ".join(sorted({q.get("kind") for q in odd})) + "); change it in TaxDome")
    old = current_items(r)
    questions, changes, removed, n_out = [], [], [], 0
    for o, n in pair_items(old, plan["items"]):
        if n is None:
            questions.append({"id": o["id"], "_destroy": True})
            removed.append(o)
            changes.append(f"remove {_label(o['kind'], o['text'])}" + (" (it has answers)" if o["answered"] else ""))
            continue
        n_out += 1
        kind = KIND[n["kind"]]
        block = kind == "rich_text_block"
        required, hint = (False, "") if block else (bool(n["required"]), n["hint"].strip())
        same_text = o is not None and _old_key(o) == _new_key(n)
        q = {"kind": kind, "text": o["html"] if same_text and block else item_text(n), "order": n_out - 1,
             "settings_attributes": {"required": required, "hint": hint}, "fields_attributes": [{"order": 0}]}
        if o is None:
            changes.append(f"add {_label(kind, normal_lines(n['text']))} as item {n_out}"
                           + (" (required)" if required else "") + (f", hint '{hint}'" if hint else ""))
        else:
            q = {"id": o["id"], **q}
            if o["settings_id"] is not None:
                q["settings_attributes"] = {"id": o["settings_id"], **q["settings_attributes"]}
            if o["fields"]:
                q["fields_attributes"] = o["fields"]
            what = []
            if not same_text:
                what.append(f"text '{o['text']}' -> '{normal_lines(n['text'])}'" if o["text"] != normal_lines(n["text"])
                            else ("now a heading" if n["kind"] == "heading" else "no longer a heading"))
            if o["required"] != required:
                what.append("required " + ("on" if required else "off"))
            if o["hint"] != hint:
                what.append(f"hint '{hint}'" if hint else "hint removed")
            if what:
                if not same_text and o["answered"]:
                    what.append("already answered: " + (f"files {', '.join(o['files'])}" if o["files"] else "an answer")
                                + " stay with it")
                changes.append(f"item {n_out} {_label(kind, o['text'])}: " + "; ".join(what))
        questions.append(q)
    kept = [o["id"] for o, n in pair_items(old, plan["items"]) if o and n]
    if [i for i in kept] != sorted(kept, key=lambda i: [o["id"] for o in old].index(i)):
        changes.append("items reordered")

    same_intro = normal_lines(html_to_text(r.get("description"))) == normal_lines("\n".join(plan["intro"]))
    if not same_intro:
        changes.append("intro rewritten")
    if (r.get("name") or "").strip() != plan["name"]:
        changes.append(f"name '{r.get('name')}' -> '{plan['name']}'")
    login_now = bool(r.get("auth_required"))
    login = login_now if require_login is None else bool(require_login)
    if login != login_now:
        changes.append("require login " + ("on" if login else "off"))
    dr = {"description": r.get("description") if same_intro else intro_html(plan["intro"]),
          "auth_required": login, "name": plan["name"], "questions_attributes": questions}
    rem_now = r.get("reminder")
    if reminders == "keep":
        if rem_now:
            dr["reminder_attributes"] = {"repeat_count": rem_now.get("repeat_count"),
                                         "repeat_delay_days": rem_now.get("repeat_delay_days")}
    elif reminders:
        dr["reminder_attributes"] = {"repeat_count": reminders[1], "repeat_delay_days": reminders[0]}
        if not reminder_matches(rem_now, reminders):
            changes.append(f"reminders {reminder_view(rem_now) if rem_now else 'off'} -> every {reminders[0]} days, "
                           f"{reminders[1]} times")
    elif rem_now:
        dr["reminder_attributes"] = {"_destroy": True}
        changes.append("reminders off")
    return {"data_request": dr}, changes, removed


def wanted_reminders(r: dict, reminders) -> tuple[int, int] | None:
    if reminders == "keep":
        rem = r.get("reminder")
        return (rem.get("repeat_delay_days"), rem.get("repeat_count")) if rem else None
    return reminders


async def request_edit(s: Session, client_ref: str, request_id, md_path: str, require_login: str | None = None,
                       reminders: str | None = None, drop_answered: bool = False, dry_run: bool = False) -> dict:
    """Change a sent request to match the markdown (from request-show, edited)."""
    path, plan = read_markdown(md_path)
    rem = "keep" if reminders is None else parse_reminders(reminders)
    login = None if require_login is None else {"on": True, "off": False}.get(str(require_login).lower())
    if require_login is not None and login is None:
        raise ToolError(BAD_ARGS, f"--require-login takes on or off, got {require_login!r}")
    client = await get_client(s, client_ref)
    r = await find_request(s, client, request_id)
    if r.get("state") == "completed" or (r.get("policy") or {}).get("can_update") is False:
        raise ToolError(REFUSED, f"request {r['id']} is {r.get('state')} and can't be edited by the tool; "
                                 "change it in TaxDome", client=client["code"])
    body, changes, removed = edit_body(r, plan, login, rem)
    result = {"ok": True, "client": client["code"], "client_name": client["name"], "request_id": r["id"],
              "name": plan["name"], "state": r.get("state"), "changes": changes}
    answered = [o for o in removed if o["answered"]]
    if answered and not drop_answered:
        raise ToolError(REFUSED, "this edit removes items the client already answered: "
                        + "; ".join(f"{_label(o['kind'], o['text'])} (files: {', '.join(o['files']) or 'none'})" for o in answered)
                        + ". Their answers would be lost from the request. Keep them, or pass drop_answered.",
                        changes=changes)
    if not changes:
        return {**result, "changed": False, "message": "the request already matches the file; nothing to change"}
    if dry_run:
        return {**result, "dry_run": True, "items_after": plan_view(plan)["items"],
                "message": f"dry run: nothing changed. {len(changes)} change(s) would be saved"}

    await api_write(s, "PATCH", f"/api/v1/clients/{client['id']}/data_requests/{r['id']}", body)
    back = await find_request(s, client, r["id"])
    diffs = compare(plan, back.get("name"), back.get("description"), back.get("questions"))
    want_login = bool(body["data_request"]["auth_required"])
    if bool(back.get("auth_required")) != want_login:
        diffs.append(f"require login is {bool(back.get('auth_required'))}")
    want_rem = wanted_reminders(r, rem)
    if not reminder_matches(back.get("reminder"), want_rem):
        diffs.append(f"reminders are {reminder_view(back.get('reminder'))}")
    ids_now = {q.get("id") for q in back.get("questions") or []}
    lost = [o["id"] for o in removed if o["id"] in ids_now]
    if lost:
        diffs.append(f"removed items still there: {lost}")
    kept = [q["id"] for q in body["data_request"]["questions_attributes"] if "id" in q and not q.get("_destroy")]
    if any(i not in ids_now for i in kept):
        diffs.append("an item that should have kept its answers was replaced")
    return {**result, "changed": True, "state": back.get("state"), "require_login": bool(back.get("auth_required")),
            "reminders": reminder_view(back.get("reminder")), "verified": not diffs,
            **({"differences": diffs} if diffs else {})}


async def request_delete(s: Session, client_ref: str, request_id, force: bool = False, dry_run: bool = False) -> dict:
    """Delete one client request, as the Requests tab's row menu Delete does. Refused when the
    client has uploaded files to it, unless force."""
    client = await get_client(s, client_ref)
    r = await find_request(s, client, request_id)
    questions = r.get("questions") or []
    files = [f for q in questions for f in _files(q)]
    answered = sum(1 for q in questions if _answered(q))
    summary = {**request_summary(r), "files_uploaded": len(files), "items_answered": answered}
    result = {"ok": True, "client": client["code"], "client_name": client["name"], "request": summary,
              "sends_email": False}
    if files and not force:
        raise ToolError(REFUSED, f"the client has uploaded {len(files)} file(s) to request {r['id']}; deleting it "
                                 "needs force (the user's yes for this request)", request=summary)
    if dry_run:
        msg = f"dry run: nothing deleted. Would delete '{r.get('name')}' ({summary['state']}, {summary['progress']} answered)"
        if files:
            msg += f"; it holds {len(files)} uploaded file(s): check in TaxDome whether they stay in the client's documents"
        return {**result, "dry_run": True, "message": msg + ". Emails no one"}
    await api_write(s, "DELETE", f"/api/v1/clients/{client['id']}/data_requests/{r['id']}")
    left = [x for x in await client_requests(s, client["id"]) if x.get("id") == r["id"]]
    result.update({"deleted": not left, "verified": not left})
    if left:
        result["message"] = "TaxDome accepted the delete but still lists the request; check the Requests tab"
    return result
