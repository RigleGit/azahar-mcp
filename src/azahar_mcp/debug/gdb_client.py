"""Lightweight GDB Remote Serial Protocol client for Azahar.

Connects to Azahar's GDB stub (--gdbport) over TCP to inspect ARM registers,
pause/continue execution, and symbolize stack backtraces on crashes/hangs.
"""

from __future__ import annotations

import socket
import struct
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .elf_inspector import ElfInspector

# Layout of Azahar's 'g' reply (src/core/gdbstub/gdbstub.cpp, ReadRegisters):
#   r0..r15 (8 hex each), cpsr (8 hex), d0..d15 (16 hex each), fpscr (8 hex), fpexc (8 hex).
# IntToGdbHex/LongToGdbHex emit the value's bytes least-significant first, i.e. the
# hex string is the little-endian byte image of the u32/u64.
CORE_REG_NAMES = [
    "r0", "r1", "r2", "r3", "r4", "r5", "r6", "r7",
    "r8", "r9", "r10", "r11", "r12", "sp", "lr", "pc",
]
NUM_VFP_D_REGS = 16

_CPSR_OFF = len(CORE_REG_NAMES) * 8
_VFP_OFF = _CPSR_OFF + 8
_FPSCR_OFF = _VFP_OFF + NUM_VFP_D_REGS * 16
_FPEXC_OFF = _FPSCR_OFF + 8

_MAX_RETRIES = 3
DEFAULT_PORT = 24689


class GdbError(RuntimeError):
    pass


def _checksum(data: bytes) -> int:
    return sum(data) & 0xFF


def _u32_le_hex(hex_str: str) -> int:
    return struct.unpack("<I", bytes.fromhex(hex_str))[0]


def _u64_le_hex(hex_str: str) -> int:
    return struct.unpack("<Q", bytes.fromhex(hex_str))[0]


def parse_g_packet(reply: str) -> dict[str, int]:
    """Decode an Azahar 'g' reply into core registers, cpsr and (if present) fpscr/fpexc."""
    regs: dict[str, int] = {}
    for i, name in enumerate(CORE_REG_NAMES):
        off = i * 8
        if off + 8 > len(reply):
            return regs
        regs[name] = _u32_le_hex(reply[off:off + 8])
    if _CPSR_OFF + 8 <= len(reply):
        regs["cpsr"] = _u32_le_hex(reply[_CPSR_OFF:_CPSR_OFF + 8])
    if _FPSCR_OFF + 8 <= len(reply):
        regs["fpscr"] = _u32_le_hex(reply[_FPSCR_OFF:_FPSCR_OFF + 8])
    if _FPEXC_OFF + 8 <= len(reply):
        regs["fpexc"] = _u32_le_hex(reply[_FPEXC_OFF:_FPEXC_OFF + 8])
    return regs


def parse_vfp_registers(reply: str) -> dict[str, int]:
    """Decode the VFP d0..d15 registers (64-bit) from an Azahar 'g' reply."""
    out: dict[str, int] = {}
    for i in range(NUM_VFP_D_REGS):
        off = _VFP_OFF + i * 16
        if off + 16 > len(reply):
            break
        out[f"d{i}"] = _u64_le_hex(reply[off:off + 16])
    return out


class GdbClient:
    def __init__(self, host: str = "127.0.0.1", port: int = DEFAULT_PORT, timeout: float = 2.0) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._rx = bytearray()

    # ------------------------------------------------------------------ connection

    def connect(self) -> None:
        if self._sock:
            return
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect((self.host, self.port))
        self._sock = s
        self._rx.clear()
        # Like gdb, ask for the stop reason first: Azahar's stub only selects
        # the running application (and halts it) on '?'. Until then every
        # register or memory request fails with E01.
        try:
            reply = self._send_packet("?")
        except BaseException:
            self.disconnect()
            raise
        if not reply or reply[0] not in "TS":
            self.disconnect()
            raise GdbError(f"Azahar's GDB stub has no application to debug (reply {reply!r})")

    def disconnect(self) -> None:
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._rx.clear()

    # ------------------------------------------------------------------ transport

    def _require_sock(self) -> socket.socket:
        if not self._sock:
            raise GdbError("not connected")
        return self._sock

    def _send_raw(self, data: bytes) -> None:
        self._require_sock().sendall(data)

    def _fill(self, deadline: float) -> None:
        """Receive more bytes into the buffer, blocking until data or the deadline."""
        sock = self._require_sock()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise GdbError("timed out waiting for GDB stub")
        sock.settimeout(remaining)
        try:
            chunk = sock.recv(4096)
        except (socket.timeout, TimeoutError) as e:
            raise GdbError("timed out waiting for GDB stub") from e
        finally:
            sock.settimeout(self.timeout)
        if not chunk:
            raise GdbError("connection closed by GDB stub")
        self._rx += chunk

    def _drain(self) -> list[str]:
        """Discard stale buffered data without blocking; return any complete packets found."""
        sock = self._require_sock()
        sock.settimeout(0.0)
        try:
            while True:
                try:
                    chunk = sock.recv(4096)
                except (BlockingIOError, InterruptedError, socket.timeout, TimeoutError):
                    break
                if not chunk:
                    break
                self._rx += chunk
        finally:
            sock.settimeout(self.timeout)

        packets: list[str] = []
        while True:
            start = self._rx.find(b"$")
            if start < 0:
                break
            end = self._rx.find(b"#", start)
            if end < 0 or len(self._rx) < end + 3:
                break
            packets.append(self._rx[start + 1:end].decode("ascii", "replace"))
            del self._rx[:end + 3]
        if packets:
            self._send_raw(b"+")
        self._rx.clear()
        return packets

    def _read_packet(self, timeout: float | None = None) -> str:
        """Read one complete `$payload#xx` packet, skipping acks; verify checksum and ack it."""
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        bad = 0
        while True:
            # Skip acks / noise before the packet start.
            start = self._rx.find(b"$")
            if start < 0:
                self._rx.clear()
                self._fill(deadline)
                continue
            if start:
                del self._rx[:start]
            end = self._rx.find(b"#")
            if end < 0 or len(self._rx) < end + 3:
                self._fill(deadline)
                continue
            body = bytes(self._rx[1:end])
            csum_txt = bytes(self._rx[end + 1:end + 3])
            del self._rx[:end + 3]
            try:
                csum = int(csum_txt, 16)
            except ValueError:
                csum = -1
            if csum != _checksum(body):
                bad += 1
                self._send_raw(b"-")
                if bad >= _MAX_RETRIES:
                    raise GdbError("too many bad checksums from GDB stub")
                continue
            self._send_raw(b"+")
            return body.decode("ascii", "replace")

    def _wait_ack(self, deadline: float) -> bool:
        """Wait for '+' (True) or '-' (False). A packet start counts as an implicit ack."""
        while True:
            while self._rx:
                c = self._rx[0]
                if c == ord("+"):
                    del self._rx[:1]
                    return True
                if c == ord("-"):
                    del self._rx[:1]
                    return False
                if c == ord("$"):
                    return True
                del self._rx[:1]
            self._fill(deadline)

    def _send_command(self, payload: str) -> None:
        data = payload.encode("ascii")
        pkt = b"$" + data + b"#" + f"{_checksum(data):02x}".encode("ascii")
        deadline = time.monotonic() + self.timeout
        for _ in range(_MAX_RETRIES):
            self._send_raw(pkt)
            if self._wait_ack(deadline):
                return
        raise GdbError(f"GDB stub rejected packet {payload!r}")

    def _send_packet(self, payload: str) -> str:
        self._drain()
        self._send_command(payload)
        return self._read_packet()

    # ------------------------------------------------------------------ public API

    def pause(self) -> None:
        """Interrupt the target (Ctrl-C / 0x03) and consume its stop reply.

        Azahar queues an interrupt received while the target is already stopped and sends
        no stop reply, so a timeout here is tolerated (target assumed already halted).
        """
        stale = self._drain()
        if any(p[:1] in ("T", "S", "W", "X") for p in stale):
            return  # A stop reply was already pending: the target is halted.
        self._send_raw(b"\x03")
        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                reply = self._read_packet(timeout=remaining)
            except GdbError as e:
                if "timed out" in str(e):
                    return
                raise
            if reply[:1] in ("T", "S", "W", "X"):
                return

    def continue_execution(self) -> None:
        """Resume execution ('c'). The stop reply arrives later and is drained then."""
        self._drain()
        self._send_command("c")

    def read_registers(self) -> dict[str, int]:
        """Read ARM core registers r0..pc, cpsr, fpscr and fpexc ('g')."""
        reply = self._send_packet("g")
        if not reply or reply.startswith("E"):
            raise GdbError(f"read registers failed: {reply}")
        try:
            return parse_g_packet(reply)
        except ValueError as e:
            raise GdbError(f"malformed register reply: {reply[:64]}") from e

    def read_memory(self, address: int, length: int) -> bytes:
        """Read memory over GDB ('m<addr>,<length>')."""
        cmd = f"m{address:x},{length:x}"
        reply = self._send_packet(cmd)
        if reply.startswith("E"):
            raise GdbError(f"memory read error: {reply}")
        return bytes.fromhex(reply)

    def backtrace(self, elf: "ElfInspector | None" = None, max_frames: int = 16) -> list[dict]:
        """Inspect backtrace using PC, LR, and frame-pointer (r11) unwinding."""
        regs = self.read_registers()
        frames = []

        pc = regs.get("pc", 0)
        lr = regs.get("lr", 0)
        r11 = regs.get("r11", 0)  # ARM frame pointer

        def describe_addr(a: int) -> dict:
            info = {"address": f"0x{a:08X}"}
            if elf:
                info["symbol"] = elf.symbolize(a)
            return info

        if pc:
            frames.append(describe_addr(pc))
        if lr and lr != pc:
            frames.append(describe_addr(lr))

        # GCC ARM frame layout (push {fp, lr}; add fp, sp, #4):
        #   [fp - 4] = caller's saved fp, [fp] = saved lr (return address).
        curr_fp = r11
        while len(frames) < max_frames:
            if curr_fp < 0x08000000 or curr_fp >= 0x0FFFFFFF:
                break
            try:
                mem = self.read_memory(curr_fp - 4, 8)
                next_fp, saved_lr = struct.unpack("<II", mem)
            except (GdbError, ValueError, struct.error):
                break
            if saved_lr and saved_lr != pc and saved_lr != lr:
                frames.append(describe_addr(saved_lr))
            if next_fp <= curr_fp or next_fp > 0x0FFFFFFF:
                break
            curr_fp = next_fp

        return frames
