"""Symbol lookup for ARM ELF files (3DS homebrew ``.elf``) using pyelftools.

No devkitARM toolchain is required on the host.
"""

from __future__ import annotations

import bisect
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from elftools.elf.elffile import ELFFile
from elftools.elf.sections import SymbolTableSection


@dataclass
class Symbol:
    name: str
    address: int
    size: int
    kind: str  # FUNC / OBJECT / ...
    demangled: str = ""

    def to_dict(self) -> dict:
        return {"name": self.name, "demangled": self.demangled or self.name,
                "address": f"0x{self.address:08X}", "size": self.size, "kind": self.kind}


def _find_cxxfilt() -> str | None:
    for name in ("c++filt", "llvm-cxxfilt", "arm-none-eabi-c++filt"):
        found = shutil.which(name)
        if found:
            return found
    devkitarm = os.environ.get("DEVKITARM")
    for base in (
        Path(devkitarm) if devkitarm else None,
        Path("/opt/devkitpro/devkitARM"),
        Path("C:/devkitPro/devkitARM"),
    ):
        if base and base.is_dir():
            for exe in ("arm-none-eabi-c++filt", "arm-none-eabi-c++filt.exe"):
                cand = base / "bin" / exe
                if cand.is_file():
                    return str(cand)
    return None


def _demangle_many(names: list[str]) -> dict[str, str]:
    tool = _find_cxxfilt()
    if not tool or not names:
        return {}
    # -n: do not strip a leading underscore (macOS/llvm default would mangle _Z names).
    args = [tool, "-n"]
    try:
        res = subprocess.run(args, input="\n".join(names), capture_output=True,
                             text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    out = res.stdout.splitlines()
    if len(out) != len(names):
        return {}
    return {n: d for n, d in zip(names, out, strict=True) if d != n}


class ElfInspector:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._member_addresses: dict[str, int] = {}
        self.symbols: list[Symbol] = []
        self.sections: list[dict] = []
        with self.path.open("rb") as f:
            elf = ELFFile(f)
            self.entry = elf.header.e_entry
            for sec in elf.iter_sections():
                if sec["sh_addr"]:
                    self.sections.append({"name": sec.name, "address": sec["sh_addr"],
                                          "size": sec["sh_size"]})
                if not isinstance(sec, SymbolTableSection):
                    continue
                for sym in sec.iter_symbols():
                    kind = sym["st_info"]["type"]
                    if not sym.name or kind not in ("STT_FUNC", "STT_OBJECT", "STT_NOTYPE"):
                        continue
                    if sym.name.startswith("$"):  # ARM mapping symbols ($a, $t, $d)
                        continue
                    addr = sym["st_value"]
                    if kind == "STT_FUNC":
                        addr &= ~1  # strip Thumb bit
                    self.symbols.append(Symbol(sym.name, addr, sym["st_size"], kind[4:]))
        mangled = [s.name for s in self.symbols if s.name.startswith("_Z")]
        dem = _demangle_many(mangled)
        for s in self.symbols:
            s.demangled = dem.get(s.name, "")
        self._index_symbols()

    def _index_symbols(self) -> None:
        self._by_name = {s.name: s for s in self.symbols}
        for s in self.symbols:
            if s.demangled:
                self._by_name.setdefault(s.demangled, s)
        self._sorted = sorted((s for s in self.symbols if s.address), key=lambda s: s.address)
        self._addrs = [s.address for s in self._sorted]

    def lookup(self, name: str) -> Symbol | None:
        """Exact match on mangled or demangled name, else unique substring match."""
        if name in self._by_name:
            return self._by_name[name]
        matches = self.find(name, limit=2)
        exact = [m for m in matches if (m.demangled or m.name).split("(")[0] == name]
        if len(exact) == 1:
            return exact[0]
        return matches[0] if len(matches) == 1 else None

    def find(self, pattern: str, limit: int = 50, kind: str | None = None) -> list[Symbol]:
        try:
            rx = re.compile(pattern)
        except re.error:
            rx = re.compile(re.escape(pattern))
        out = []
        for s in self.symbols:
            if kind and s.kind != kind.upper():
                continue
            if rx.search(s.name) or (s.demangled and rx.search(s.demangled)):
                out.append(s)
                if len(out) >= limit:
                    break
        return out

    def symbolize(self, address: int) -> str:
        i = bisect.bisect_right(self._addrs, address) - 1
        if i < 0:
            return f"0x{address:08X}"
        s = self._sorted[i]
        off = address - s.address
        if s.size and off >= s.size and off > 0x10000:
            return f"0x{address:08X}"
        return f"{s.demangled or s.name}+0x{off:X}"

    def resolve(self, target: str | int) -> int:
        """Resolve an address, symbol, 'symbol+0x10' or 'var.member'; see :func:`resolve_address`."""
        return resolve_address(target, self)

    def resolve_symbol(self, target: str) -> int:
        """Resolve 'symbol', 'symbol+off' / 'symbol-off' or a 'var.member.path' (no plain numbers)."""
        t = target.strip()
        off = 0
        if t not in self._by_name:
            m = re.fullmatch(r"(.+?)\s*([+-])\s*(0[xX][0-9a-fA-F]+|\d+)", t)
            if m:
                t, sign, num = m.group(1), m.group(2), m.group(3)
                off = int(num, 0) * (1 if sign == "+" else -1)
        if "." in t and t not in self._by_name:
            if t not in self._member_addresses:
                self._member_addresses[t] = self._resolve_members(t)
            return self._member_addresses[t] + off
        return self._unique_symbol(t).address + off

    def _unique_symbol(self, name: str) -> Symbol:
        """Like :meth:`lookup`, but raise KeyError naming the candidates when ambiguous."""
        if name in self._by_name:
            return self._by_name[name]
        matches = self.find(re.escape(name), limit=len(self.symbols) or 1)
        exact = [m for m in matches if (m.demangled or m.name).split("(")[0] == name]
        if len(exact) == 1:
            return exact[0]
        candidates = exact or matches
        if len(candidates) == 1:
            return candidates[0]
        if not candidates:
            raise KeyError(f"Symbol not found: {name!r}")
        shown = ", ".join(sorted({c.demangled or c.name for c in candidates})[:10])
        more = f" (+{len(candidates) - 10} more)" if len(candidates) > 10 else ""
        raise KeyError(f"Ambiguous symbol {name!r}; candidates: {shown}{more}")

    def _resolve_members(self, path: str) -> int:
        root, *members = path.split(".")
        symbol = self._by_name.get(root)
        if symbol is None:
            raise KeyError(f"No static ELF symbol {root!r}")
        with self.path.open("rb") as stream:
            elf = ELFFile(stream)
            if not elf.has_dwarf_info(strict=True):
                raise ValueError("Member paths require a matching ELF built with debug info")
            dwarf = elf.get_dwarf_info(relocate_dwarf_sections=False)
            location = bytes([0x03]) + symbol.address.to_bytes(
                elf.elfclass // 8, "little" if elf.little_endian else "big"
            )
            for cu in dwarf.iter_CUs():
                for die in cu.iter_DIEs():
                    attr = die.attributes.get("DW_AT_location")
                    if die.tag != "DW_TAG_variable" or not attr or attr.form != "DW_FORM_exprloc":
                        continue
                    if bytes(attr.value) == location and "DW_AT_type" in die.attributes:
                        return self._member_address(die.get_DIE_from_attribute("DW_AT_type"),
                                                    symbol.address, members)
        raise ValueError(f"No static DWARF location for {root!r}")

    @staticmethod
    def _member_address(die, address: int, members: list[str]) -> int:
        for name in members:
            while die.tag in {"DW_TAG_typedef", "DW_TAG_const_type", "DW_TAG_volatile_type"}:
                die = die.get_DIE_from_attribute("DW_AT_type")
            if die.tag not in {"DW_TAG_structure_type", "DW_TAG_class_type", "DW_TAG_union_type"}:
                raise ValueError(f"{name!r} requires an inline struct, class or union")
            member = next((child for child in die.iter_children()
                           if child.tag == "DW_TAG_member" and "DW_AT_name" in child.attributes
                           and child.attributes["DW_AT_name"].value == name.encode()), None)
            if member is None:
                raise KeyError(f"Unknown member {name!r}")
            offset = member.attributes.get("DW_AT_data_member_location")
            if (offset is None and die.tag != "DW_TAG_union_type") or (
                offset is not None and not isinstance(offset.value, int)
            ) or "DW_AT_bit_size" in member.attributes:
                raise ValueError(f"{name!r} does not have a fixed byte offset")
            address += offset.value if offset else 0
            die = member.get_DIE_from_attribute("DW_AT_type")
        return address


ADDRESS_MAX = 0xFFFFFFFF


def resolve_address(target: str | int, elf: ElfInspector | None = None) -> int:
    """Resolve a memory target to a 32-bit 3DS address.

    - ``int`` or ``"0x..."``: hexadecimal address.
    - only decimal digits (``"4096"``): decimal address, with or without an ELF.
    - anything else: ``symbol``, ``symbol+off`` or ``var.member.path`` through ``elf``.
      Words such as ``"cafe"`` or ``"add"`` are never read as hex.

    Raises KeyError when a symbol is missing or ambiguous (listing the
    candidates) and ValueError for out-of-range addresses or for symbolic
    targets without an ELF.
    """
    if isinstance(target, bool):
        raise ValueError(f"Invalid memory target: {target!r}")
    if isinstance(target, int):
        address = target
    elif isinstance(target, str) and target.strip():
        t = target.strip()
        if re.fullmatch(r"0[xX][0-9a-fA-F]+", t):
            address = int(t, 16)
        elif re.fullmatch(r"[0-9]+", t):
            address = int(t, 10)
        elif elf is None:
            raise ValueError(
                f"{t!r} is not a numeric address (use 0x... or decimal); "
                "symbol names need an ELF with symbols"
            )
        else:
            address = elf.resolve_symbol(t)
    else:
        raise ValueError(f"Invalid memory target: {target!r}")
    if not 0 <= address <= ADDRESS_MAX:
        raise ValueError(f"Address outside the 3DS address space: {target!r} -> {address:#x}")
    return address
