"""Rebuild captures/webapp-api-routes.txt: download the web app's JS bundles and pull out the
method and path of every call its generated API client makes.

    uv run python scripts/webapp_routes.py <empty dir for the bundles> > captures/webapp-api-routes.txt
"""
import asyncio, os, re, sys
from pathlib import Path

from taxdome_tool import config
from taxdome_tool.browser import Session

PAT = re.compile(r'(\w+)=`(/api/[^`]+)`,(\w+)=class\{.{0,600}?return (?:\w+)\.(get|post|put|patch|delete|del)\(', re.S)


async def fetch(out: Path):
    async with Session(downloads=False) as s:
        urls = set()
        s.page.on("response", lambda r: urls.add(r.url) if r.url.split("?")[0].endswith(".js") else None)
        await s.goto(config.BASE_URL + "/app")
        await s.page.wait_for_timeout(6000)
        urls |= set(await s.page.evaluate("() => [...document.scripts].map(x => x.src).filter(Boolean)"))
        for u in sorted(urls):
            r = await s.context.request.get(u)
            name = re.sub(r"[^A-Za-z0-9._-]", "_", u.split("/")[-1].split("?")[0])[:120]
            (out / name).write_text(await r.text())


def routes(folder: Path):
    seen = set()
    for f in os.listdir(folder):
        for m in PAT.finditer((folder / f).read_text(errors="ignore")):
            seen.add(({"del": "DELETE"}.get(m.group(4), m.group(4).upper()), m.group(2)))
    for meth, path in sorted(seen, key=lambda x: (x[1], x[0])):
        print(meth, path)
    print(len(seen), "routes", file=sys.stderr)


if __name__ == "__main__":
    out = Path(sys.argv[1]); out.mkdir(parents=True, exist_ok=True)
    asyncio.run(fetch(out))
    routes(out)
