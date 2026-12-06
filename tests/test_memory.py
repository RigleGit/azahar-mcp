import struct
from types import SimpleNamespace

import pytest

from azahar_mcp import server
from azahar_mcp.debug.elf_inspector import ElfInspector, Symbol, resolve_address


def fake_elf(*symbols: tuple[str, int]) -> ElfInspector:
    elf = object.__new__(ElfInspector)
    elf._member_addresses = {}
    elf.symbols = [Symbol(name, address, 4, "OBJECT") for name, address in symbols]
    elf._index_symbols()
    return elf


ELF = fake_elf(("add_item", 0x100100), ("address_book", 0x100200), ("cafe", 0x100300),
               ("g_counter", 0x100400))


@pytest.mark.parametrize("elf", [None, ELF])
def test_numeric_targets_with_and_without_elf(elf):
    assert resolve_address("4096", elf) == 4096
    assert resolve_address("0x10", elf) == 0x10
    assert resolve_address(" 0X1F ", elf) == 0x1F
    assert resolve_address(0x20, elf) == 0x20


def test_symbols_offsets_and_words_that_look_like_hex():
    assert resolve_address("g_counter", ELF) == 0x100400
    assert resolve_address("g_counter+0x10", ELF) == 0x100410
    assert resolve_address("g_counter + 8", ELF) == 0x100408
    assert resolve_address("g_counter-4", ELF) == 0x1003FC
    assert resolve_address("cafe", ELF) == 0x100300  # a symbol, never hex 0xCAFE
    assert ELF.resolve("cafe") == 0x100300
    assert ELF.resolve("4096") == 4096


def test_ambiguous_and_missing_symbols():
    with pytest.raises(KeyError, match="add_item.*address_book"):
        resolve_address("add", ELF)
    with pytest.raises(KeyError, match="not found"):
        resolve_address("nothing_here", ELF)


def test_symbolic_target_without_elf_is_a_clear_error():
    with pytest.raises(ValueError, match="need an ELF"):
        resolve_address("cafe", None)
    with pytest.raises(ValueError, match="need an ELF"):
        resolve_address("g_counter+4", None)


@pytest.mark.parametrize("target", ["0x100000000", "4294967296", -1, "g_counter-0x200000"])
def test_out_of_range(target):
    with pytest.raises(ValueError, match="address space"):
        resolve_address(target, ELF)


@pytest.mark.parametrize("target", ["", "   ", True, None])
def test_invalid_targets(target):
    with pytest.raises(ValueError):
        resolve_address(target, ELF)


class Rpc:
    def __init__(self) -> None:
        self.mem = bytearray(64)
        self.writes: list[tuple[int, bytes]] = []
        self.reads: list[tuple[int, int]] = []

    def read(self, address: int, size: int) -> bytes:
        self.reads.append((address, size))
        return bytes(self.mem[address : address + size])

    def write(self, address: int, data: bytes) -> None:
        self.writes.append((address, data))
        self.mem[address : address + len(data)] = data


@pytest.fixture
def live(monkeypatch):
    rpc = Rpc()
    monkeypatch.setattr(server, "state", server.State())
    server.state.attached = True
    server.state.rpc = rpc
    server.state.elf = fake_elf(("g_counter", 8))
    return rpc


def test_read_formats_and_default_sizes(live):
    struct.pack_into("<Q", live.mem, 8, 0x1122334455667788)
    assert server.azahar_read_memory("g_counter", format="u64")["value"] == 0x1122334455667788
    assert server.azahar_read_memory("8", format="u8")["value"] == 0x88
    assert server.azahar_read_memory("0x8", format="u16")["value"] == 0x7788
    assert server.azahar_read_memory("g_counter")["value"] == 0x55667788
    assert live.reads == [(8, 8), (8, 1), (8, 2), (8, 4)]
    assert server.azahar_read_memory("g_counter", 2, "bytes")["value"] == "8877"


@pytest.mark.parametrize(("size", "fmt"), [(2, "u32"), (4, "u64"), (None, "bytes"), (0, "u8"),
                                           (4097, "bytes"), (4, "s32")])
def test_read_rejects_bad_size_or_format(live, size, fmt):
    with pytest.raises(ValueError):
        server.azahar_read_memory("g_counter", size, fmt)
    assert live.reads == []


def test_write_formats(live):
    server.azahar_write_memory("g_counter", "0x1122334455667788", "u64")
    server.azahar_write_memory("0", "255", "u8")
    server.azahar_write_memory("16", "hi", "cstring")
    server.azahar_write_memory("20", "beef", "bytes")
    assert live.writes == [
        (8, struct.pack("<Q", 0x1122334455667788)), (0, b"\xff"), (16, b"hi\0"), (20, b"\xbe\xef"),
    ]


@pytest.mark.parametrize(("data", "fmt"), [("256", "u8"), ("0x10000", "u16"), ("-1", "u32"),
                                           ("0x10000000000000000", "u64"), ("1", "s8"),
                                           ("oops", "u32"), ("zz", "bytes")])
def test_write_rejects_bad_values(live, data, fmt):
    with pytest.raises(ValueError):
        server.azahar_write_memory("g_counter", data, fmt)
    assert live.writes == []


def test_scenario_validation_reports_ambiguous_symbol():
    elf = fake_elf(("add_item", 0x100), ("address_book", 0x200))
    steps = [{"assert_memory": {"target": "add", "equals": 1}}]
    with pytest.raises(ValueError, match="Step 1: .*Ambiguous"):
        server.validate_live_scenario(steps, elf)
    with pytest.raises(ValueError, match="Step 1: .*need an ELF"):
        server.validate_live_scenario(steps, None)
    server.validate_live_scenario([{"assert_memory": {"target": "4096", "equals": 1}}], None)


def test_attach_mode_screenshot_dir(live, tmp_path):
    server.state.attached_output = tmp_path / "attach"
    assert server._screenshot_dir() == tmp_path / "attach" / "screenshots"
    server.state.attached = False
    server.state.attached_output = None
    server.state.session = SimpleNamespace(log_dir=tmp_path / "logs" / "app_t")
    assert server._screenshot_dir() == tmp_path / "logs" / "app_t" / "screenshots"
