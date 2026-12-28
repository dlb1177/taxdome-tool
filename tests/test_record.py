"""record's HAR sanitizing. No browser."""

import base64
import json

from taxdome_tool import record
from taxdome_tool.sensitive import REMOVED


def _entry(method, url, req_headers, post=None, resp_text=None, encoding=None):
    content = {"text": resp_text} if resp_text is not None else {}
    if encoding:
        content["encoding"] = encoding
    e = {
        "request": {"method": method, "url": url, "headers": req_headers, "cookies": [{"name": "s", "value": "x"}]},
        "response": {"status": 200, "headers": [{"name": "Set-Cookie", "value": "_session=abc"}],
                     "cookies": [{"name": "_session", "value": "abc"}], "content": content},
    }
    if post is not None:
        e["request"]["postData"] = post
    return e


def test_sanitize_strips_secrets_and_sensitive_fields():
    har = {"log": {"entries": [
        _entry("PUT", "https://portal.example.com/api/v3/firm/clients/1",
               [{"name": "Cookie", "value": "_session=abc"}, {"name": "X-CSRF-Token", "value": "tok"},
                {"name": "Authorization", "value": "Bearer z"}, {"name": "Accept", "value": "application/json"}],
               post={"mimeType": "application/json",
                     "text": json.dumps({"authenticity_token": "t", "client": {"ssn": "123-45-6789", "name": "A"}})},
               resp_text=json.dumps({"client": {"custom_fields": [{"id": 5, "value": "x"}]},
                                     "defs": [{"id": 5, "name": "Date of Birth"}]})),
        _entry("POST", "https://portal.example.com/form", [],
               post={"mimeType": "application/x-www-form-urlencoded", "text": "authenticity_token=abc&x=1",
                     "params": [{"name": "authenticity_token", "value": "abc"}]},
               resp_text=base64.b64encode(b"%PDF-1.7 binary\xff\xfe").decode(), encoding="base64"),
    ]}}
    out = record.sanitize_har(har)
    e0, e1 = out["log"]["entries"]
    h = {x["name"]: x["value"] for x in e0["request"]["headers"]}
    assert h["Cookie"] == h["X-CSRF-Token"] == h["Authorization"] == REMOVED
    assert h["Accept"] == "application/json"
    assert e0["request"]["cookies"] == [] and e0["response"]["cookies"] == []
    assert e0["response"]["headers"][0]["value"] == REMOVED
    body = json.loads(e0["request"]["postData"]["text"])
    assert body["authenticity_token"] == REMOVED and body["client"]["ssn"] == REMOVED and body["client"]["name"] == "A"
    resp = json.loads(e0["response"]["content"]["text"])
    assert resp["client"]["custom_fields"][0]["value"] == REMOVED
    assert "abc" not in e1["request"]["postData"]["text"]
    assert e1["request"]["postData"]["params"][0]["value"] == REMOVED
    assert e1["response"]["content"]["text"] == REMOVED  # binary body dropped


def test_url_filter_keeps_api_and_pages_only():
    f = record.har_url_filter()
    base = "https://portal.example.com"
    assert f.match(base + "/api/v1/firm/proposals/1")
    assert f.match(base + "/app/clients/TC1/profile")
    assert not f.match(base + "/packs/main.js")
    assert not f.match(base + "/assets/logo.svg?v=2")
    assert not f.match(base + "/cdn-cgi/challenge-platform/h/g/jsd/oneshot/x")
    assert not f.match("https://sentry.io/api/1/envelope/")


def test_summarize_lists_writes_in_order():
    har = {"log": {"entries": [
        _entry("GET", "https://p/api/a?x=1", []), _entry("GET", "https://p/api/a?x=2", []),
        _entry("PUT", "https://p/api/b", []), _entry("DELETE", "https://p/api/c?y=1", []),
    ]}}
    s = record.summarize(har)
    assert s["requests"][0] == {"method": "GET", "path": "/api/a", "status": 200, "count": 2}
    assert [w["method"] for w in s["writes"]] == ["PUT", "DELETE"]
    assert s["writes"][1]["query"] == "y=1"
