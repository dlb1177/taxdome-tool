import importlib
import stat
from pathlib import Path

import pytest

from taxdome_tool import config


@pytest.fixture
def reload_config(monkeypatch):
    """Reload config under test env vars, then restore it for the other tests."""
    def _reload(**env):
        for k in ("TAXDOME_SCRATCH", "TAXDOME_TOOL_HOME", "TAXDOME_BASE"):
            monkeypatch.delenv(k, raising=False)
        for k, v in env.items():
            monkeypatch.setenv(k, str(v))
        return importlib.reload(config)

    yield _reload
    monkeypatch.undo()
    importlib.reload(config)


def test_scratch_defaults_inside_tool_home(reload_config, tmp_path):
    c = reload_config(TAXDOME_TOOL_HOME=tmp_path / "home")
    assert c.SCRATCH_DIR == tmp_path / "home" / "scratch"


def test_scratch_setting_moves_downloads(reload_config, tmp_path):
    c = reload_config(TAXDOME_TOOL_HOME=tmp_path / "home", TAXDOME_SCRATCH=tmp_path / "dl")
    assert c.SCRATCH_DIR == tmp_path / "dl"
    assert c.PROFILE_DIR == tmp_path / "home" / "profile"  # sign-in stays where it was


def test_scratch_setting_expands_tilde(reload_config):
    c = reload_config(TAXDOME_SCRATCH="~/taxdome-downloads")
    assert c.SCRATCH_DIR == Path.home() / "taxdome-downloads"


def test_new_scratch_folder_is_private(reload_config, tmp_path):
    c = reload_config(TAXDOME_TOOL_HOME=tmp_path / "home", TAXDOME_SCRATCH=tmp_path / "dl")
    c.ensure_dirs()
    assert stat.S_IMODE((tmp_path / "dl").stat().st_mode) == 0o700


def test_existing_scratch_folder_keeps_its_permissions(reload_config, tmp_path):
    (tmp_path / "dl").mkdir()
    (tmp_path / "dl").chmod(0o755)
    c = reload_config(TAXDOME_TOOL_HOME=tmp_path / "home", TAXDOME_SCRATCH=tmp_path / "dl")
    c.ensure_dirs()
    assert stat.S_IMODE((tmp_path / "dl").stat().st_mode) == 0o755


def test_portal_address_comes_from_the_env_then_the_file(reload_config, tmp_path):
    (tmp_path / "portal_url").write_text("https://portal.firm.example/\n")
    assert reload_config(TAXDOME_TOOL_HOME=tmp_path).BASE_URL == "https://portal.firm.example"
    c = reload_config(TAXDOME_TOOL_HOME=tmp_path, TAXDOME_BASE="https://other.example/")
    assert c.BASE_URL == "https://other.example"
    c.require_portal()


@pytest.mark.parametrize("text", [None, "", "http://portal.firm.example"])
def test_missing_or_insecure_portal_address_is_refused(reload_config, tmp_path, text):
    if text is not None:
        (tmp_path / "portal_url").write_text(text)
    c = reload_config(TAXDOME_TOOL_HOME=tmp_path)
    with pytest.raises(Exception) as e:
        c.require_portal()
    assert e.value.code == "not_configured" and str(tmp_path / "portal_url") in e.value.message
