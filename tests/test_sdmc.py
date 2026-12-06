from types import SimpleNamespace

import pytest

from azahar_mcp import server
from azahar_mcp.session import PreparedSession


@pytest.fixture
def sd(tmp_path, monkeypatch):
    sdmc = tmp_path / "sdmc"
    library = tmp_path / "library"
    (library / "games").mkdir(parents=True)
    (library / "games" / "rom.bin").write_text("real data")
    (sdmc / "3ds" / "app").mkdir(parents=True)
    (sdmc / "3ds" / "app" / "settings.xml").write_text("<x/>")
    (sdmc / "linked").symlink_to(library, target_is_directory=True)
    (tmp_path / "outside.txt").write_text("secret")
    monkeypatch.setattr(server.state, "session",
                        PreparedSession(sandbox=SimpleNamespace(sdmc_dir=sdmc), app_name="app"))
    return SimpleNamespace(sdmc=sdmc, library=library, root=tmp_path)


def test_delete_symlink_keeps_library(sd):
    assert server.azahar_manage_sdmc("delete", "linked") == {"status": "deleted"}
    assert not (sd.sdmc / "linked").exists()
    assert (sd.library / "games" / "rom.bin").read_text() == "real data"


def test_delete_inside_link_is_refused(sd):
    with pytest.raises(ValueError):
        server.azahar_manage_sdmc("delete", "linked/games")
    assert (sd.library / "games" / "rom.bin").exists()


@pytest.mark.parametrize("path", ["../outside.txt", "3ds/../../outside.txt", "/etc/passwd"])
def test_traversal_and_absolute_rejected(sd, path):
    for action in ("read", "write", "delete"):
        with pytest.raises(ValueError):
            server.azahar_manage_sdmc(action, path, "x")
    assert (sd.root / "outside.txt").read_text() == "secret"


@pytest.mark.parametrize("path", ["", ".", "3ds/.."])
def test_delete_root_rejected(sd, path):
    with pytest.raises(ValueError):
        server.azahar_manage_sdmc("delete", path)
    assert (sd.sdmc / "3ds" / "app" / "settings.xml").exists()


def test_list_root_and_linked_dir(sd):
    root = server.azahar_manage_sdmc("list")
    assert root["base"] == "."
    assert {i["name"] for i in root["items"]} == {"3ds", "linked"}
    linked = server.azahar_manage_sdmc("list", "linked/games")
    assert linked["base"] == "linked/games"
    assert [i["name"] for i in linked["items"]] == ["rom.bin"]


def test_read_write_and_linked_read_only(sd):
    assert server.azahar_manage_sdmc("read", "3ds/app/settings.xml")["content"] == "<x/>"
    assert server.azahar_manage_sdmc("read", "linked/games/rom.bin")["content"] == "real data"
    server.azahar_manage_sdmc("write", "3ds/app/new.txt", "hi")
    assert (sd.sdmc / "3ds" / "app" / "new.txt").read_text() == "hi"
    with pytest.raises(ValueError, match="read-only"):
        server.azahar_manage_sdmc("write", "linked/games/rom.bin", "oops")
    assert (sd.library / "games" / "rom.bin").read_text() == "real data"


def test_clean_cache_skips_symlinks(sd, monkeypatch):
    cache = sd.sdmc / "3ds" / "app" / "cache"
    cache.mkdir()
    (cache / "tmp.bin").write_text("c")
    monkeypatch.setattr(server.state.session, "profile", {"sdmc": {"exclude": ["3ds/app/cache", "linked"]}})
    result = server.azahar_manage_sdmc("clean_cache")
    assert result["cleared"] == ["3ds/app/cache"]
    assert cache.is_dir() and not any(cache.iterdir())
    assert (sd.library / "games" / "rom.bin").exists()
