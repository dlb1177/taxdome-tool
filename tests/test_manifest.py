import os
import time
import zipfile

import pytest

from taxdome_tool import manifest as m
from taxdome_tool.errors import ToolError


def _zip(path, entries):
    with zipfile.ZipFile(path, "w") as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return path


def test_extract_and_manifest(tmp_path):
    zp = _zip(tmp_path / "a.zip", {"2025/a.pdf": b"%PDF-1", "2025/sub/b.txt": b"hello", "top.csv": b"x,y"})
    files = m.safe_extract(zp, tmp_path / "files")
    assert len(files) == 3
    man = m.build_manifest(tmp_path / "files")
    by = {e["relative_path"]: e for e in man}
    assert set(by) == {"2025/a.pdf", "2025/sub/b.txt", "top.csv"}
    assert by["2025/sub/b.txt"]["folder"] == "2025/sub"
    assert by["2025/sub/b.txt"]["size"] == 5
    assert by["top.csv"]["folder"] == ""
    assert os.path.isabs(by["top.csv"]["path"])


def test_manifest_skips_mac_junk(tmp_path):
    (tmp_path / ".DS_Store").write_bytes(b"x")
    (tmp_path / "._a.pdf").write_bytes(b"x")
    (tmp_path / "a.pdf").write_bytes(b"x")
    assert [e["name"] for e in m.build_manifest(tmp_path)] == ["a.pdf"]


@pytest.mark.parametrize("evil", ["../escape.txt", "/abs.txt", "a/../../escape.txt"])
def test_zip_slip_refused(tmp_path, evil):
    zp = _zip(tmp_path / "evil.zip", {evil: b"x"})
    with pytest.raises(ToolError) as e:
        m.safe_extract(zp, tmp_path / "out")
    assert e.value.code == "bad_download"
    assert not (tmp_path / "escape.txt").exists()


def test_bad_zip(tmp_path):
    bad = tmp_path / "x.zip"
    bad.write_bytes(b"not a zip")
    with pytest.raises(ToolError):
        m.safe_extract(bad, tmp_path / "out")


def test_unicode_names(tmp_path):
    zp = _zip(tmp_path / "u.zip", {"Résumé — 2025.pdf": b"x"})
    m.safe_extract(zp, tmp_path / "out")
    assert m.build_manifest(tmp_path / "out")[0]["name"] == "Résumé — 2025.pdf"


def test_new_job_dir_unique(tmp_path):
    a = m.new_job_dir("TC1", "Private/3. Tax", root=tmp_path)
    b = m.new_job_dir("TC1", "Private/3. Tax", root=tmp_path)
    assert a != b and a.exists() and b.exists()
    assert "/" not in a.name


def _age(path, hours):
    past = time.time() - hours * 3600
    os.utime(path, (past, past))


def test_cleanup_age_cutoff(tmp_path):
    old = m.new_job_dir("TC1", "old", root=tmp_path)
    new = m.new_job_dir("TC1", "new", root=tmp_path)
    for d in (old, new):
        (d / "f").write_bytes(b"12345")
    _age(old, 48)
    res = m.cleanup(24, root=tmp_path)
    assert res["removed"] == 1 and res["kept"] == 1 and res["bytes_freed"] >= 5
    assert not old.exists() and new.exists()
    res = m.cleanup(None, root=tmp_path)
    assert res["removed"] == 1
    assert list(tmp_path.iterdir()) == []


def test_cleanup_missing_root(tmp_path):
    assert m.cleanup(None, root=tmp_path / "nope")["removed"] == 0


def test_new_job_dir_marked_and_marker_not_in_manifest(tmp_path):
    job = m.new_job_dir("TC1", None, root=tmp_path)
    assert (job / m.JOB_MARKER).is_file()
    (job / "a.pdf").write_bytes(b"x")
    assert [e["name"] for e in m.build_manifest(job)] == ["a.pdf"]


def test_cleanup_leaves_everything_it_did_not_make(tmp_path):
    """A shared downloads folder: only the tool's own job folders go, even with no age limit."""
    job = m.new_job_dir("TC1", None, root=tmp_path)
    mine = tmp_path / "My notes"
    mine.mkdir()
    (mine / "keep.txt").write_bytes(b"keep")
    (tmp_path / "loose.pdf").write_bytes(b"keep")
    (tmp_path / "20261201-101010-TC1-all").mkdir()  # job-like name, but no marker, outside HOME
    (tmp_path / "link").symlink_to(job, target_is_directory=True)
    for p in tmp_path.iterdir():
        _age(p, 72)
    res = m.cleanup(None, root=tmp_path)
    assert res["removed"] == 1 and res["skipped"] == 4
    assert not job.exists()
    assert (mine / "keep.txt").exists() and (tmp_path / "loose.pdf").exists()
    assert (tmp_path / "20261201-101010-TC1-all").exists()


def test_cleanup_legacy_job_names_only_inside_tool_home(tmp_path, monkeypatch):
    """Unmarked job folders from before the marker are still cleaned in the tool's own folder."""
    from taxdome_tool import config

    home = tmp_path / "home"
    monkeypatch.setattr(config, "HOME", home)
    legacy = home / "scratch" / "20261201-101010-TC1-all"
    other = home / "scratch" / "something-else"
    for d in (legacy, other):
        d.mkdir(parents=True)
    res = m.cleanup(None, root=home / "scratch")
    assert res["removed"] == 1 and res["skipped"] == 1
    assert not legacy.exists() and other.exists()


def test_cleanup_debug_removes_plain_files(tmp_path):
    (tmp_path / "20261201-101010-step.png").write_bytes(b"x")
    assert m.cleanup(None, root=tmp_path, jobs_only=False)["removed"] == 1


@pytest.mark.parametrize("text,hours", [("24h", 24), ("30m", 0.5), ("2d", 48), ("0", 0), ("1.5h", 1.5)])
def test_parse_age(text, hours):
    assert m.parse_age(text) == pytest.approx(hours)


def test_parse_age_bad():
    with pytest.raises(ToolError):
        m.parse_age("yesterday")
