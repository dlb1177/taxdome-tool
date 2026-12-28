"""Scratch directories, safe unzip, manifests and cleanup. No browser here."""

from __future__ import annotations

import os
import re
import shutil
import time
import zipfile
from pathlib import Path, PurePosixPath

from . import config
from .errors import ToolError


# Every job folder carries this file. Cleanup removes only folders that have it, so a scratch
# folder set with TAXDOME_SCRATCH can hold other things without the tool ever deleting them.
JOB_MARKER = ".taxdome-download"
# Job folders made before the marker existed, recognised by name inside the tool's own folder.
_LEGACY_JOB_NAME = re.compile(r"\d{8}-\d{6}-.+")


def _slug(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-")
    return s[:60] or "x"


def new_job_dir(client: str, folder: str | None, root: Path | None = None) -> Path:
    root = root or config.SCRATCH_DIR
    stamp = time.strftime("%Y%m%d-%H%M%S")
    name = f"{stamp}-{_slug(client)}" + (f"-{_slug(folder)}" if folder else "-all")
    d = root / name
    n = 1
    while d.exists():
        n += 1
        d = root / f"{name}-{n}"
    d.mkdir(parents=True)
    (d / JOB_MARKER).write_text("Made by taxdome-tool. Deleted automatically after 24 hours.\n")
    return d


def is_job_dir(entry: Path, legacy_names: bool = False) -> bool:
    """A folder new_job_dir made: a real directory (not a link) holding JOB_MARKER. With
    legacy_names, an unmarked folder named like a job (20261207-143000-...) also counts."""
    if entry.is_symlink() or not entry.is_dir():
        return False
    if (entry / JOB_MARKER).is_file():
        return True
    return legacy_names and bool(_LEGACY_JOB_NAME.fullmatch(entry.name))


def _inside(path: Path, parent: Path) -> bool:
    path, parent = path.resolve(), parent.resolve()
    return path == parent or parent in path.parents


def safe_extract(zip_path: Path, dest: Path) -> list[Path]:
    """Extract a zip, refusing entries that would land outside dest (zip-slip) or are links."""
    dest = dest.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    out: list[Path] = []
    try:
        zf = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile as e:
        raise ToolError("bad_download", f"downloaded file is not a valid zip: {e}") from None
    with zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            pp = PurePosixPath(name)
            if pp.is_absolute() or ".." in pp.parts:
                raise ToolError("bad_download", f"zip entry escapes folder: {name}")
            # symlink entries carry S_IFLNK in the high bits of external_attr
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                continue
            target = (dest / Path(*pp.parts)).resolve()
            if dest not in target.parents and target != dest:
                raise ToolError("bad_download", f"zip entry escapes folder: {name}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            out.append(target)
    return out


def build_manifest(files_dir: Path) -> list[dict]:
    """One entry per file: name, absolute path, path relative to the download, size, folder."""
    files_dir = files_dir.resolve()
    entries = []
    for root, dirs, files in os.walk(files_dir):
        dirs.sort()
        for fname in sorted(files):
            if fname in {".DS_Store", JOB_MARKER} or fname.startswith("._"):
                continue
            p = Path(root) / fname
            rel = p.relative_to(files_dir)
            folder = rel.parent.as_posix()
            entries.append(
                {
                    "name": fname,
                    "path": str(p),
                    "relative_path": rel.as_posix(),
                    "folder": "" if folder == "." else folder,
                    "size": p.stat().st_size,
                }
            )
    return entries


def cleanup(
    older_than_hours: float | None = None,
    root: Path | None = None,
    now: float | None = None,
    jobs_only: bool = True,
) -> dict:
    """Delete scratch job folders older than the cutoff (default: everything when None).

    jobs_only (the default) removes only the job folders new_job_dir made and leaves every
    other file and folder in root alone ("skipped"). Pass False only for a folder the tool
    owns outright, such as DEBUG_DIR."""
    root = root or config.SCRATCH_DIR
    now = now if now is not None else time.time()
    removed, kept, skipped, freed = [], 0, 0, 0
    if not root.exists():
        return {"removed": 0, "kept": 0, "skipped": 0, "bytes_freed": 0, "removed_dirs": []}
    legacy = _inside(root, config.HOME)
    for entry in sorted(root.iterdir()):
        if jobs_only and not is_job_dir(entry, legacy_names=legacy):
            skipped += 1
            continue
        age_h = (now - entry.stat().st_mtime) / 3600
        if older_than_hours is not None and age_h < older_than_hours:
            kept += 1
            continue
        size = _tree_size(entry)
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            entry.unlink(missing_ok=True)
        removed.append(entry.name)
        freed += size
    return {"removed": len(removed), "kept": kept, "skipped": skipped, "bytes_freed": freed, "removed_dirs": removed}


def _tree_size(p: Path) -> int:
    if p.is_file():
        return p.stat().st_size
    total = 0
    for root, _, files in os.walk(p):
        for f in files:
            try:
                total += (Path(root) / f).stat().st_size
            except OSError:
                pass
    return total


def parse_age(text: str) -> float:
    """'24h' -> 24.0, '30m' -> 0.5, '2d' -> 48.0, '0' -> 0 (hours)."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*", text or "")
    if not m:
        raise ToolError("bad_args", f"cannot read age '{text}'; use e.g. 24h, 30m, 2d")
    n, unit = float(m.group(1)), m.group(2) or "h"
    return n * {"s": 1 / 3600, "m": 1 / 60, "h": 1, "d": 24}[unit]
