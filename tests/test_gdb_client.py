"""Tests for the GDB Remote Serial Protocol client (no emulator required)."""

from __future__ import annotations

import socket
import struct
from collections import deque

import pytest

from azahar_mcp.debug.gdb_client import (
    GdbClient,
    GdbError,
    parse_g_packet,
    parse_vfp_registers,
)


def pkt(payload: str) -> bytes:
    data = payload.encode("ascii")
    return b"$" + data + b"#" + f"{sum(data) & 0xFF:02x}".encode("ascii")


def u32_hex(v: int) -> str:
    # Mirrors Azahar's IntToGdbHex: bytes least-significant first.
    return struct.pack("<I", v).hex()


def u64_hex(v: int) -> str:
    # Mirrors Azahar's LongToGdbHex.
    return struct.pack("<Q", v).hex()


def make_g_reply(core: list[int], cpsr: int, d: list[int], fpscr: int, fpexc: int) -> str:
    return (
        "".join(u32_hex(v) for v in core)
        + u32_hex(cpsr)
        + "".join(u64_hex(v) for v in d)
        + u32_hex(fpscr)
        + u32_hex(fpexc)
    )


class FakeSock:
    """Scripted stub socket.

    `pending` holds bytes already sitting in the receive buffer (stale data).
    `handler(sent_bytes)` returns a list of chunks the "stub" sends back, each
    delivered by a separate recv() call (to exercise split reads).
    """

    def __init__(self, handler=None, pending: list[bytes] | None = None) -> None:
        self.handler = handler or (lambda data: [])
        self.rx: deque[bytes] = deque(pending or [])
        self.sent: list[bytes] = []
        self.timeout: float | None = 2.0

    def settimeout(self, t):
        self.timeout = t

    def sendall(self, data: bytes) -> None:
        self.sent.append(bytes(data))
        self.rx.extend(self.handler(bytes(data)))

    def recv(self, n: int) -> bytes:
        if not self.rx:
            if self.timeout == 0.0:
                raise BlockingIOError
            raise socket.timeout("timed out")
        chunk = self.rx.popleft()
        if len(chunk) > n:
            self.rx.appendleft(chunk[n:])
            chunk = chunk[:n]
        return chunk

    def close(self) -> None:
        pass


def client_with(sock: FakeSock, timeout: float = 0.2) -> GdbClient:
    c = GdbClient(timeout=timeout)
    c._sock = sock  # type: ignore[assignment]
    return c


CORE = [0x1000 + i for i in range(13)] + [0x0FFFFF00, 0x00100ABC, 0x00101234]
D = [0x1122334455667788 + i for i in range(16)]


# --------------------------------------------------------------------- 'g' layout


def test_parse_g_packet_azahar_layout():
    reply = make_g_reply(CORE, 0x6000001F, D, 0x03000000, 0x40000000)
    assert len(reply) == 16 * 8 + 8 + 16 * 16 + 8 + 8
    regs = parse_g_packet(reply)
    assert regs["r0"] == 0x1000
    assert regs["r12"] == 0x100C
    assert regs["sp"] == 0x0FFFFF00
    assert regs["lr"] == 0x00100ABC
    assert regs["pc"] == 0x00101234
    assert regs["cpsr"] == 0x6000001F
    assert regs["fpscr"] == 0x03000000
    assert regs["fpexc"] == 0x40000000
    assert "f0" not in regs and "fps" not in regs
    vfp = parse_vfp_registers(reply)
    assert vfp["d0"] == D[0] and vfp["d15"] == D[15]


def test_little_endian_hex_encoding():
    # pc = 0x00101234 is sent by IntToGdbHex as "34121000".
    reply = make_g_reply(CORE, 0, D, 0, 0)
    assert reply[15 * 8:16 * 8] == "34121000"


def test_read_registers_over_wire():
    reply = make_g_reply(CORE, 0x10, D, 0, 0)
    sock = FakeSock(lambda data: [b"+", pkt(reply)] if data == pkt("g") else [])
    regs = client_with(sock).read_registers()
    assert regs["pc"] == 0x00101234
    assert regs["cpsr"] == 0x10
    assert sock.sent[-1] == b"+"  # reply acknowledged


# --------------------------------------------------------------------- framing


def test_packet_split_across_recvs():
    reply = pkt("deadbeef")
    chunks = [b"+", reply[:1], reply[1:4], reply[4:-2], reply[-2:-1], reply[-1:]]
    sock = FakeSock(lambda data: chunks if data.startswith(b"$m") else [])
    assert client_with(sock).read_memory(0x100000, 4) == bytes.fromhex("deadbeef")


def test_ack_and_packet_in_same_chunk():
    sock = FakeSock(lambda data: [b"+" + pkt("cafebabe")] if data.startswith(b"$m") else [])
    assert client_with(sock).read_memory(0, 4) == bytes.fromhex("cafebabe")


def test_bad_checksum_is_nacked_and_retransmission_accepted():
    good = pkt("01020304")
    bad = good[:-2] + b"00"

    def handler(data):
        if data.startswith(b"$m"):
            return [b"+", bad]
        if data == b"-":
            return [good]  # stub retransmits
        return []

    sock = FakeSock(handler)
    assert client_with(sock).read_memory(0, 4) == bytes([1, 2, 3, 4])
    assert b"-" in sock.sent
    assert sock.sent[-1] == b"+"


def test_nack_from_stub_triggers_resend():
    calls = {"n": 0}

    def handler(data):
        if data.startswith(b"$m"):
            calls["n"] += 1
            return [b"-"] if calls["n"] == 1 else [b"+", pkt("aa")]
        return []

    sock = FakeSock(handler)
    assert client_with(sock).read_memory(0, 1) == b"\xaa"
    assert calls["n"] == 2


def test_timeout_raises_gdb_error():
    sock = FakeSock(lambda data: [b"+"])  # acks but never replies
    with pytest.raises(GdbError):
        client_with(sock, timeout=0.05).read_memory(0, 4)


# --------------------------------------------------------------------- desync


def test_stale_stop_reply_is_drained_before_command():
    # A stop reply from an earlier 'c' (e.g. breakpoint hit) is sitting in the buffer.
    stale = [pkt("T05"), b"+"]
    reply = make_g_reply(CORE, 0x10, D, 0, 0)
    sock = FakeSock(lambda data: [b"+", pkt(reply)] if data == pkt("g") else [], pending=stale)
    regs = client_with(sock).read_registers()
    assert regs["pc"] == 0x00101234


def test_pause_consumes_stop_reply():
    reply = make_g_reply(CORE, 0, D, 0, 0)

    def handler(data):
        if data == b"\x03":
            stop = pkt("T020f:34121000;")
            return [pkt("O6869"), stop[:5], stop[5:]]  # console output, then split stop reply
        if data == pkt("g"):
            return [b"+", pkt(reply)]
        return []

    sock = FakeSock(handler)
    c = client_with(sock)
    c.pause()
    assert not sock.rx  # nothing left to desync the next command
    assert c.read_registers()["pc"] == 0x00101234


def test_pause_tolerates_no_stop_reply_when_already_halted():
    sock = FakeSock(lambda data: [])
    client_with(sock, timeout=0.05).pause()  # must not raise
    assert sock.sent == [b"\x03"]


def test_pause_skips_interrupt_if_stop_reply_already_pending():
    sock = FakeSock(lambda data: [], pending=[pkt("T05")])
    client_with(sock).pause()
    assert b"\x03" not in sock.sent


def test_continue_consumes_ack():
    reply = make_g_reply(CORE, 0, D, 0, 0)

    def handler(data):
        if data == b"$c#63":
            return [b"+"]
        if data == pkt("g"):
            return [b"+", pkt(reply)]
        return []

    sock = FakeSock(handler)
    c = client_with(sock)
    c.continue_execution()
    assert b"$c#63" in sock.sent
    assert not sock.rx


# --------------------------------------------------------------------- backtrace


def test_backtrace_walks_gcc_frames():
    # Frame chain: fp0 -> fp1 -> fp2 -> 0 (end).
    fp0, fp1, fp2 = 0x0FFFF000, 0x0FFFF100, 0x0FFFF200
    mem = {
        # [fp-4] = saved fp, [fp] = saved lr
        fp0 - 4: struct.pack("<II", fp1, 0x00102000),
        fp1 - 4: struct.pack("<II", fp2, 0x00103000),
        fp2 - 4: struct.pack("<II", 0, 0x00104000),
    }
    core = list(CORE)
    core[11] = fp0
    reply = make_g_reply(core, 0, D, 0, 0)

    def handler(data):
        if data == pkt("g"):
            return [b"+", pkt(reply)]
        if data.startswith(b"$m"):
            body = data[2:data.index(b"#")].decode()
            addr_s, len_s = body.split(",")
            addr, ln = int(addr_s, 16), int(len_s, 16)
            data_bytes = mem.get(addr)
            if data_bytes is None or len(data_bytes) != ln:
                return [b"+", pkt("E01")]
            return [b"+", pkt(data_bytes.hex())]
        return []

    frames = client_with(FakeSock(handler)).backtrace()
    addrs = [f["address"] for f in frames]
    assert addrs == [
        "0x00101234",  # pc
        "0x00100ABC",  # lr
        "0x00102000",
        "0x00103000",
        "0x00104000",
    ]


def test_backtrace_respects_max_frames_and_symbolizes():
    class Elf:
        def symbolize(self, a):
            return f"sym_{a:x}"

    reply = make_g_reply(CORE, 0, D, 0, 0)  # r11 = 0x100B, outside stack range
    sock = FakeSock(lambda data: [b"+", pkt(reply)] if data == pkt("g") else [])
    frames = client_with(sock).backtrace(elf=Elf(), max_frames=16)  # type: ignore[arg-type]
    assert frames == [
        {"address": "0x00101234", "symbol": "sym_101234"},
        {"address": "0x00100ABC", "symbol": "sym_100abc"},
    ]


def _serve_once(replies):
    """A one-connection TCP stub that answers each received packet from ``replies``."""
    import socket as _socket
    import threading

    server_sock = _socket.socket()
    server_sock.bind(("127.0.0.1", 0))
    server_sock.listen(1)
    received = []

    def run():
        conn, _ = server_sock.accept()
        with conn:
            buf = b""
            while True:
                try:
                    chunk = conn.recv(1024)
                except OSError:
                    return
                if not chunk:
                    return
                buf += chunk
                while b"#" in buf and len(buf) >= buf.index(b"#") + 3:
                    start = buf.find(b"$")
                    end = buf.index(b"#")
                    payload = buf[start + 1:end].decode()
                    buf = buf[end + 3:]
                    received.append(payload)
                    conn.sendall(b"+" + replies.get(payload, pkt("")))
                buf = buf.lstrip(b"+")

    threading.Thread(target=run, daemon=True).start()
    return server_sock, received


def test_connect_selects_the_application_with_stop_reason():
    server_sock, received = _serve_once({"?": pkt("T0505:00001000;")})
    client = GdbClient(port=server_sock.getsockname()[1], timeout=1.0)
    client.connect()
    assert received == ["?"]
    client.disconnect()
    server_sock.close()


def test_connect_fails_without_an_application():
    server_sock, _ = _serve_once({"?": pkt("W00")})
    client = GdbClient(port=server_sock.getsockname()[1], timeout=1.0)
    with pytest.raises(GdbError, match="no application"):
        client.connect()
    assert client._sock is None
    server_sock.close()
