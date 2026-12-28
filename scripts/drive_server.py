"""For building and repairs only: hold one headless session on the tool's own profile (so no
session is bumped) and run commands that scripts/drive.py drops in <dir>/cmds/. Every /api/
request the page makes is logged, redacted, to <dir>/calls.jsonl.

    uv run python scripts/drive_server.py &          # dir: $TAXDOME_DRIVE_DIR or the tool's debug/drive
    uv run python scripts/drive.py '{"a": "goto", "url": "/clients/1000001/info", "shot": 1, "dt": 1}'
    uv run python scripts/drive.py '{"a": "quit"}'

Commands: goto url | click sel [nth] | fill sel value | type text | press key | eval js | wait |
          drag sel to [pos {x, y}].
Options: after (ms), shot (screenshot), full, dt (list visible data-test names), scope.
Use a test client only, and delete the log when done
(rm -rf the drive folder): it can hold client data even redacted.
"""
import asyncio, json, os, sys, time, traceback
from pathlib import Path
from taxdome_tool.browser import Session
from taxdome_tool import config, sensitive
D = Path(os.environ.get("TAXDOME_DRIVE_DIR") or config.DEBUG_DIR / "drive")
for sub in ("cmds", "res"):
    (D / sub).mkdir(parents=True, exist_ok=True)
LOG = D / "calls.jsonl"

async def main():
    async with Session(headless=True, downloads=False) as s:
        page = s.page
        async def on_resp(r):
            req = r.request
            if "/api/" not in req.url or req.resource_type not in ("xhr", "fetch"):
                return
            try:
                body = await r.text()
            except Exception:
                body = None
            rec = {"t": time.strftime("%H:%M:%S"), "method": req.method, "url": req.url.replace(config.BASE_URL, ""),
                   "status": r.status,
                   "req": sensitive.redact_text_body(req.post_data) if req.post_data else None,
                   "resp": (sensitive.redact_text_body(body)[:30000] if body else None)}
            with LOG.open("a") as fh:
                fh.write(json.dumps(rec) + "\n")
        page.on("response", lambda r: asyncio.ensure_future(on_resp(r)))
        (D / "ready").write_text("1")
        while True:
            cmds = sorted((D / "cmds").glob("*.json"))
            if not cmds:
                await asyncio.sleep(0.3); continue
            f = cmds[0]; c = json.loads(f.read_text()); f.unlink()
            out = {"cmd": c}
            try:
                a = c["a"]
                if a == "quit":
                    (D / "res" / (f.stem + ".json")).write_text(json.dumps({"ok": True})); return
                if a == "goto":
                    await s.goto(config.BASE_URL + c["url"]); await page.wait_for_timeout(c.get("wait", 4000))
                elif a == "click":
                    loc = page.locator(c["sel"]).nth(c.get("nth", 0)); await loc.click(timeout=10000)
                elif a == "fill":
                    loc = page.locator(c["sel"]).nth(c.get("nth", 0)); await loc.fill(c["value"], timeout=10000)
                elif a == "type":
                    await page.keyboard.type(c["text"], delay=30)
                elif a == "press":
                    await page.keyboard.press(c["key"])
                elif a == "eval":
                    out["value"] = await page.evaluate(c["js"])
                elif a == "drag":
                    src = page.locator(c["sel"]).nth(c.get("nth", 0))
                    dst = page.locator(c["to"]).nth(0)
                    kw = {"target_position": c["pos"]} if c.get("pos") else {}
                    await src.drag_to(dst, timeout=10000, **kw)
                elif a == "wait":
                    pass
                await page.wait_for_timeout(c.get("after", 1500))
                if c.get("shot"):
                    p = D / "res" / (f.stem + ".png")
                    await page.screenshot(path=str(p), full_page=c.get("full", False)); out["shot"] = str(p)
                if c.get("dt"):
                    out["dt"] = await page.evaluate("""(scope) => { const root = scope ? document.querySelector(scope) : document;
                      if (!root) return null;
                      return [...new Set([...root.querySelectorAll('[data-test]')].filter(e => e.offsetParent !== null).map(e => e.getAttribute('data-test')))] }""", c.get("scope"))
                out["ok"] = True
            except Exception as e:
                out["ok"] = False; out["error"] = str(e).splitlines()[0][:500]
            (D / "res" / (f.stem + ".json")).write_text(json.dumps(out, default=str))

asyncio.run(main())
