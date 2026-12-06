"""Minimal Cemuhook (DSU) UDP server feeding live touch input to Azahar.

Azahar's ``engine:cemuhookudp`` client connects to this server and maps
``touch_1`` onto the 3DS bottom screen. The sandbox configures the touch
calibration as min 0,0 / max 320,240 so coordinates are sent in 3DS pixels.

Protocol (little endian):
    header: char[4] magic ("DSUS" server / "DSUC" client), u16 version (1001),
            u16 payload length (bytes after the 16-byte header),
            u32 crc32 (computed with this field zeroed), u32 sender id
    payload: u32 message type + body
        0x100000 version, 0x100001 port info, 0x100002 pad data
"""

from __future__ import annotations

import random
import socket
import struct
import threading
import time
import zlib

PROTOCOL_VERSION = 1001
MSG_VERSION = 0x100000
MSG_PORT_INFO = 0x100001
MSG_PAD_DATA = 0x100002

DSU_PORT = 26760  # Cemuhook default; the sandbox points Azahar's touch client here
SEND_RATE_HZ = 250
CLIENT_TIMEOUT_S = 5.0


def _packet(server_id: int, msg_type: int, body: bytes) -> bytes:
    payload = struct.pack("<I", msg_type) + body
    header = struct.pack("<4sHHII", b"DSUS", PROTOCOL_VERSION, len(payload), 0, server_id)
    data = bytearray(header + payload)
    crc = zlib.crc32(bytes(data)) & 0xFFFFFFFF
    struct.pack_into("<I", data, 8, crc)
    return bytes(data)


def _port_info(pad: int) -> bytes:
    # id, state(2=connected), model(2=full gyro), connection(1=usb), mac[6], battery(5=full)
    return struct.pack("<BBBB6sB", pad, 2, 2, 1, bytes([0, 0, 0, 0, 0, pad + 1]), 5)


def parse_client_packet(data: bytes) -> tuple[int, bytes] | None:
    if len(data) < 20 or data[:4] != b"DSUC":
        return None
    _, ver, length, crc, _cid = struct.unpack("<4sHHII", data[:16])
    if ver != PROTOCOL_VERSION or length != len(data) - 16:
        return None
    check = bytearray(data)
    struct.pack_into("<I", check, 8, 0)
    if zlib.crc32(bytes(check)) & 0xFFFFFFFF != crc:
        return None
    msg_type = struct.unpack("<I", data[16:20])[0]
    return msg_type, data[20:]


class DsuServer:
    def __init__(self, host: str = "127.0.0.1", port: int = DSU_PORT, pad_index: int = 0) -> None:
        self.host, self.port, self.pad = host, port, pad_index
        self.server_id = random.getrandbits(32)
        self._sock: socket.socket | None = None
        self._clients: dict[tuple[str, int], float] = {}
        self._lock = threading.Lock()
        self._touch: tuple[int, int] | None = None
        self._counter = 0
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    # -- lifecycle -----------------------------------------------------------
    def start(self) -> None:
        if self._sock:
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self.port))
        sock.settimeout(0.2)
        self._sock = sock
        self._stop.clear()
        for fn in (self._recv_loop, self._send_loop):
            t = threading.Thread(target=fn, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=1)
        self._threads.clear()
        if self._sock:
            self._sock.close()
            self._sock = None

    @property
    def connected(self) -> bool:
        now = time.time()
        with self._lock:
            return any(now - t < CLIENT_TIMEOUT_S for t in self._clients.values())

    # -- touch API -------------------------------------------------------------
    def set_touch(self, x: int | None, y: int | None = None) -> None:
        with self._lock:
            self._touch = None if x is None else (max(0, min(319, int(x))), max(0, min(239, int(y or 0))))

    def tap(self, x: int, y: int, hold_ms: int = 80) -> None:
        self.set_touch(x, y)
        time.sleep(hold_ms / 1000)
        self.set_touch(None)

    def drag(self, x1: int, y1: int, x2: int, y2: int, ms: int = 400, steps: int | None = None) -> None:
        n = steps or max(2, ms // 8)
        for i in range(n + 1):
            t = i / n
            self.set_touch(round(x1 + (x2 - x1) * t), round(y1 + (y2 - y1) * t))
            time.sleep(ms / 1000 / n)
        self.set_touch(None)

    # -- internals ---------------------------------------------------------------
    def _pad_data(self) -> bytes:
        with self._lock:
            touch = self._touch
            self._counter += 1
            counter = self._counter
        active = 1 if touch else 0
        tx, ty = touch if touch else (0, 0)
        body = _port_info(self.pad) + struct.pack("<B", 1)  # is_pad_active
        body += struct.pack("<I", counter)
        body += bytes(2)            # digital buttons
        body += bytes(2)            # home, touch click
        body += bytes([128] * 4)    # sticks centered
        body += bytes(12)           # analog buttons
        body += struct.pack("<BBHH", active, 0, tx, ty)  # touch 1
        body += struct.pack("<BBHH", 0, 0, 0, 0)         # touch 2
        body += struct.pack("<Q", int(time.time() * 1e6))
        body += struct.pack("<fff", 0.0, 1.0, 0.0)  # accel (gravity on Y)
        body += struct.pack("<fff", 0.0, 0.0, 0.0)  # gyro
        assert len(body) == 80
        return _packet(self.server_id, MSG_PAD_DATA, body)

    def _recv_loop(self) -> None:
        while not self._stop.is_set():
            try:
                data, addr = self._sock.recvfrom(1024)  # type: ignore[union-attr]
            except (socket.timeout, OSError):
                continue
            parsed = parse_client_packet(data)
            if not parsed:
                continue
            msg_type, body = parsed
            if msg_type == MSG_VERSION:
                self._sock.sendto(_packet(self.server_id, MSG_VERSION,  # type: ignore[union-attr]
                                          struct.pack("<H", PROTOCOL_VERSION)), addr)
            elif msg_type == MSG_PORT_INFO:
                count = struct.unpack("<i", body[:4])[0] if len(body) >= 4 else 0
                for i in range(max(0, min(4, count))):
                    if body[4 + i] == self.pad:
                        self._sock.sendto(_packet(self.server_id, MSG_PORT_INFO,  # type: ignore[union-attr]
                                                  _port_info(self.pad) + b"\0"), addr)
            elif msg_type == MSG_PAD_DATA:
                with self._lock:
                    self._clients[addr] = time.time()

    def _send_loop(self) -> None:
        period = 1.0 / SEND_RATE_HZ
        while not self._stop.is_set():
            start = time.time()
            with self._lock:
                clients = [a for a, t in self._clients.items() if start - t < CLIENT_TIMEOUT_S]
            if clients:
                pkt = self._pad_data()
                for addr in clients:
                    try:
                        self._sock.sendto(pkt, addr)  # type: ignore[union-attr]
                    except OSError:
                        pass
            time.sleep(max(0.0, period - (time.time() - start)))
