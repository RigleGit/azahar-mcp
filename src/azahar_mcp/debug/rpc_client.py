"""Client for Azahar's built-in UDP RPC server (Debugging > enable_rpc_server).

Wire format (little endian), see ``scripting/AzaharRPC.py`` shipped with Azahar:
    header  = u32 version, u32 request_id, u32 request_type, u32 data_size
    payload = up to 1024 bytes per request in this client
"""

from __future__ import annotations

import random
import socket
import struct
import threading
from dataclasses import dataclass

CURRENT_REQUEST_VERSION = 2
LEGACY_REQUEST_VERSION = 1
MAX_REQUEST_DATA_SIZE = 1024
MAX_PACKET_SIZE = MAX_REQUEST_DATA_SIZE + 0x10
DEFAULT_PORT = 45987

READ_MEMORY = 1
WRITE_MEMORY = 2
PROCESS_LIST = 3
SET_GET_PROCESS = 4
TAKE_SCREENSHOT = 5
READ_SCREENSHOT = 6
SAVE_STATE = 9
LOAD_STATE = 10
SET_INPUT = 11


class RpcError(RuntimeError):
    pass


@dataclass
class ProcessInfo:
    pid: int
    title_id: int
    name: str

    def to_dict(self) -> dict:
        return {"pid": self.pid, "title_id": f"{self.title_id:016X}", "name": self.name}


class AzaharRpc:
    def __init__(self, host: str = "127.0.0.1", port: int = DEFAULT_PORT,
                 timeout: float = 1.0, retries: int = 2) -> None:
        self.addr = (host, port)
        self.timeout = timeout
        self.retries = retries
        self._lock = threading.RLock()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.settimeout(timeout)
        self._process_ready = False
        self._version: int | None = None

    def close(self) -> None:
        self._sock.close()

    # -- transport -------------------------------------------------------
    def _request(self, req_type: int, data: bytes, *, native: bool = False, capture: bool = False) -> bytes:
        with self._lock:
            version = self._negotiate()
            if native and version != CURRENT_REQUEST_VERSION:
                raise RpcError("This operation requires Azahar RPC v2 (Azahar 2127 or newer)")
            return self._exchange(version, req_type, data, capture=capture)

    def _negotiate(self) -> int:
        if self._version is None:
            probe = struct.pack("<II", 0, 0)
            for version in (CURRENT_REQUEST_VERSION, LEGACY_REQUEST_VERSION):
                try:
                    reply = self._exchange(version, PROCESS_LIST, probe)
                except RpcError as exc:
                    last_error = str(exc)
                    continue
                if reply == bytes(4):
                    self._version = version
                    break
                last_error = f"invalid process-list probe reply for RPC v{version}"
            else:
                raise RpcError(f"Could not negotiate Azahar RPC v2 or v1: {last_error}")
        return self._version

    def require_native(self) -> None:
        with self._lock:
            if self._negotiate() != CURRENT_REQUEST_VERSION:
                raise RpcError("This operation requires Azahar RPC v2 (Azahar 2127 or newer)")

    def _exchange(self, version: int, req_type: int, data: bytes, *, capture: bool = False) -> bytes:
        if len(data) > MAX_REQUEST_DATA_SIZE:
            raise ValueError("request too large")
        with self._lock:
            last_err: Exception | None = None
            single_request = capture or req_type in {SAVE_STATE, LOAD_STATE}
            for _ in range(1 if single_request else self.retries + 1):
                req_id = random.getrandbits(32)
                packet = struct.pack("<IIII", version, req_id, req_type, len(data)) + data
                try:
                    self._sock.settimeout(30 if capture else 20 if single_request else self.timeout)
                    self._sock.sendto(packet, self.addr)
                    while True:
                        raw = self._sock.recv(MAX_PACKET_SIZE)
                        if len(raw) < 16:
                            continue
                        ver, rid, rtype, size = struct.unpack("<IIII", raw[:16])
                        if rid != req_id:
                            continue  # stale reply from a timed-out request
                        if ver != version or rtype != req_type or size != len(raw) - 16:
                            raise RpcError("malformed RPC reply")
                        return raw[16:]
                except socket.timeout as e:
                    last_err = e
                except ConnectionRefusedError as e:
                    last_err = e
            raise RpcError(f"no RPC reply from {self.addr[0]}:{self.addr[1]} "
                           f"(is Azahar running with enable_rpc_server=true?): {last_err}")

    # -- API ---------------------------------------------------------------
    def process_list(self) -> list[ProcessInfo]:
        out: list[ProcessInfo] = []
        start = 0
        while True:
            reply = self._request(PROCESS_LIST, struct.pack("<II", start, (MAX_REQUEST_DATA_SIZE - 4) // 0x14))
            if len(reply) < 4:
                raise RpcError("invalid process-list reply")
            count = struct.unpack_from("<I", reply)[0]
            if len(reply) != 4 + count * 0x14:
                raise RpcError("invalid process-list reply size")
            if count == 0:
                break
            body = reply[4:]
            for i in range(count):
                pid, tid, name = struct.unpack("<IQ8s", body[i * 0x14:(i + 1) * 0x14])
                out.append(ProcessInfo(pid, tid, name.rstrip(b"\0").decode("ascii", "replace")))
            start += count
        return out

    def _ensure_process_ready(self) -> None:
        """Prevent READ/WRITE_MEMORY before a 3DS process exists (avoids Azahar RPC null deref)."""
        if self._process_ready:
            return
        procs = self.process_list()
        if not procs:
            raise RpcError("no 3DS process running yet")
        self._process_ready = True

    def read(self, address: int, size: int) -> bytes:
        self._ensure_process_ready()
        out = bytearray()
        while size > 0:
            chunk = min(size, MAX_REQUEST_DATA_SIZE)
            reply = self._request(READ_MEMORY, struct.pack("<II", address, chunk))
            if not reply or len(reply) > chunk:
                raise RpcError(f"read failed at 0x{address:08X}")
            out += reply
            address += len(reply)
            size -= len(reply)
        return bytes(out)

    def write(self, address: int, data: bytes) -> None:
        self._ensure_process_ready()
        while data:
            chunk = data[:MAX_REQUEST_DATA_SIZE - 8]
            self._request(WRITE_MEMORY, struct.pack("<II", address, len(chunk)) + chunk)
            address += len(chunk)
            data = data[len(chunk):]

    def read_u32(self, address: int) -> int:
        return struct.unpack("<I", self.read(address, 4))[0]

    def write_u32(self, address: int, value: int) -> None:
        self.write(address, struct.pack("<I", value & 0xFFFFFFFF))

    def set_input(self, buttons: int = 0, touch: tuple[int, int] | None = None,
                  circle_pad: tuple[int, int] | None = None) -> None:
        flags = (4 if touch is not None else 0) | (8 if circle_pad is not None else 0)
        self._request(
            SET_INPUT,
            struct.pack("<IIHHhh", buttons, flags, *(touch or (0, 0)), *(circle_pad or (0, 0))),
            native=True,
        )

    def screenshot(self) -> bytes:
        with self._lock:
            return self._read_screenshot()

    def _read_screenshot(self) -> bytes:
        reply = self._request(TAKE_SCREENSHOT, bytes(8), native=True, capture=True)
        if len(reply) != 16:
            raise RpcError("Invalid RPC screenshot metadata")
        status, width, height, size = struct.unpack("<IIII", reply)
        if status != 0:
            reason = {1: "unsupported renderer", 2: "busy", 3: "timeout", 4: "encoding failed"}.get(status, status)
            raise RpcError(f"RPC screenshot failed: {reason}")
        if not width or not height or not 0 < size <= 64 * 1024 * 1024:
            raise RpcError("Invalid RPC screenshot dimensions or size")
        png = bytearray()
        while len(png) < size:
            chunk = min(size - len(png), MAX_REQUEST_DATA_SIZE)
            data = self._request(READ_SCREENSHOT, struct.pack("<II", len(png), chunk), native=True)
            if not data or len(data) > chunk:
                raise RpcError("Incomplete RPC screenshot data")
            png.extend(data)
        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
            raise RpcError("RPC screenshot is not a PNG")
        return bytes(png)


    def request_state(self, slot: int, *, load: bool) -> None:
        response = self._request(LOAD_STATE if load else SAVE_STATE,
                                 struct.pack("<II", slot, 0), native=True)
        if response != struct.pack("<I", 1):
            raise RpcError(f"Azahar rejected the state request for slot {slot}")

    def reset_process(self) -> None:
        with self._lock:
            self._process_ready = False
