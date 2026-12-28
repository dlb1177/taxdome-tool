"""Send one command to scripts/drive_server.py and print its result (see that file)."""
import json, os, sys, time
from pathlib import Path
from taxdome_tool import config

D = Path(os.environ.get("TAXDOME_DRIVE_DIR") or config.DEBUG_DIR / "drive")
c = json.loads(sys.argv[1]); name = f"{time.time():.3f}"
(D / "cmds" / (name + ".json")).write_text(json.dumps(c))
r = D / "res" / (name + ".json")
for _ in range(600):
    if r.exists():
        time.sleep(0.2); print(r.read_text()[:6000]); break
    time.sleep(0.25)
else:
    print("timeout")
