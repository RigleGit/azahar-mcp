from azahar_mcp.config_sandbox import QtIni


def test_qt_ini_parse_and_set():
    sample = """[Debugging]
enable_rpc_server=false
enable_rpc_server\\default=true
gdbstub_port=24689

[UI]
confirmClose=true
"""
    ini = QtIni.parse(sample)
    assert ini.get("Debugging", "enable_rpc_server") == "false"
    assert ini.get("Debugging", "gdbstub_port") == "24689"

    ini.set("Debugging", "enable_rpc_server", True)
    assert ini.get("Debugging", "enable_rpc_server") == "true"
    assert ini.get("Debugging", "enable_rpc_server\\default") == "false"

    dumped = ini.dumps()
    assert "enable_rpc_server=true" in dumped
    assert "enable_rpc_server\\default=false" in dumped


def test_cross_platform_paths_and_link_fallback(tmp_path, monkeypatch):
    from azahar_mcp import config_sandbox

    for sys_name, expected_tail in (
        ("Darwin", ("Library", "Application Support", "Azahar")),
        ("Linux", (".local", "share", "azahar-emu")),
        ("Windows", ("AppData", "Roaming", "Azahar")),
    ):
        monkeypatch.setattr(config_sandbox.platform, "system", lambda s=sys_name: s)
        udir = config_sandbox.user_dir_for_home(tmp_path)
        assert udir.parts[-len(expected_tail) :] == expected_tail

    # Verify _link_entry falls back cleanly to copy when symlink_to raises OSError (e.g. Windows without privileges)
    src_dir = tmp_path / "src_books"
    src_dir.mkdir()
    (src_dir / "book1.epub").write_text("epub data", encoding="utf-8")
    dst_dir = tmp_path / "dst_books"

    def fail_symlink(*_args, **_kwargs):
        raise OSError("WinError 1314: privilege not held")

    monkeypatch.setattr(type(dst_dir), "symlink_to", fail_symlink)
    config_sandbox._link_entry(src_dir, dst_dir)
    assert (dst_dir / "book1.epub").read_text(encoding="utf-8") == "epub data"
