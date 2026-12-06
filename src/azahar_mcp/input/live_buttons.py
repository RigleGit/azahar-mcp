"""Live button/touch injection through the optional in-app RPC mailbox.

The target homebrew must link ``include/azahar_mcp_mailbox.h`` (or an
equivalent struct named ``g_azahar_mcp_input``); its address is resolved from
the ELF symbol table, or given explicitly.
"""

from __future__ import annotations

import random
import struct
import time

from ..debug.rpc_client import AzaharRpc, RpcError
from .buttons import live_mask
from .scenario import DEFAULTS

MAGIC = 0x50434D41
# Mailbox layout (include/azahar_mcp_mailbox.h), u32 fields: magic 0x00, version 0x04,
# seq 0x08, ack 0x0C, keys 0x10, frames 0x14, flags 0x18, touch x/y u16 0x1C,
# frame 0x20, active 0x24, user[6] 0x28. read_state unpacks 0x00..0x27 in one go.
OFF_MAGIC, OFF_SEQ, OFF_ACK, OFF_KEYS, OFF_USER = 0x00, 0x08, 0x0C, 0x10, 0x28
MAILBOX_SIZE = 0x40
SYMBOL = "g_azahar_mcp_input"

FRAME_MS = 1000.0 / 59.83


def key_mask(names: list[str] | str) -> int:
    return live_mask(names)


class MailboxError(RuntimeError):
    pass


class Mailbox:
    def __init__(self, rpc: AzaharRpc, address: int) -> None:
        self.rpc = rpc
        self.address = address

    def read_state(self) -> dict:
        raw = self.rpc.read(self.address, MAILBOX_SIZE)
        magic, ver, seq, ack, keys, frames, flags, tx, ty, frame, active = struct.unpack_from(
            "<7IHHII", raw)
        user = list(struct.unpack_from("<6I", raw, OFF_USER))
        return {"magic_ok": magic == MAGIC, "version": ver, "seq": seq, "ack": ack,
                "frame": frame, "active": active, "user": user}

    def available(self) -> bool:
        try:
            return self.rpc.read_u32(self.address + OFF_MAGIC) == MAGIC
        except RpcError:
            return False

    def send(self, keys: int = 0, frames: int = 6, touch: tuple[int, int] | None = None,
             wait: bool = True, timeout: float = 3.0, until_done: bool = True) -> dict:
        """Hold ``keys`` (+ optional touch) for ``frames`` app frames."""
        if not self.available():
            raise MailboxError("mailbox not found (magic mismatch) - is this a debug build "
                               f"with {SYMBOL}?")
        flags = 1 if touch else 0
        tx, ty = touch if touch else (0, 0)
        body = struct.pack("<IIIHH", keys & 0xFFFFFFFF, max(1, frames), flags,
                           max(0, min(319, tx)), max(0, min(239, ty)))
        self.rpc.write(self.address + OFF_KEYS, body)
        seq = random.randint(1, 0xFFFFFFFE)
        self.rpc.write_u32(self.address + OFF_SEQ, seq)
        if not wait:
            return {"seq": seq}
        deadline = time.time() + timeout
        while time.time() < deadline:
            st = self.read_state()
            if st["ack"] == seq and (st["active"] == 0 or not until_done):
                return st
            time.sleep(0.01)
        st = self.read_state()
        if st["ack"] != seq:
            raise MailboxError("app did not consume the command (paused, suspended, or "
                               "not running its main loop?)")
        return st

    def press(self, names: list[str] | str, hold_ms: float = DEFAULTS["hold_ms"],
              after_ms: float = DEFAULTS["after_ms"]) -> dict:
        st = self.send(key_mask(names), frames=max(1, round(hold_ms / FRAME_MS)))
        # One idle frame so the next press produces a fresh rising edge.
        time.sleep(max(after_ms, FRAME_MS * 2) / 1000)
        return st

    def tap(self, x: int, y: int, hold_ms: float = DEFAULTS["tap.hold_ms"],
            after_ms: float = DEFAULTS["after_ms"]) -> dict:
        st = self.send(0, frames=max(1, round(hold_ms / FRAME_MS)), touch=(x, y))
        time.sleep(max(after_ms, FRAME_MS * 2) / 1000)
        return st

    def drag(self, x1: int, y1: int, x2: int, y2: int, ms: float = DEFAULTS["drag.ms"]) -> None:
        n = max(2, round(ms / FRAME_MS))
        for i in range(n + 1):
            t = i / n
            # Hold each point a few frames and only wait for the ack, so the
            # stylus never lifts between points.
            self.send(0, frames=6, touch=(round(x1 + (x2 - x1) * t), round(y1 + (y2 - y1) * t)),
                      until_done=(i == n))
            time.sleep(max(0.0, ms / n / 1000 - 0.004))
        time.sleep(FRAME_MS * 3 / 1000)
