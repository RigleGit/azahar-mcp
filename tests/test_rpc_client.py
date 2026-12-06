import socket
import struct
from threading import Thread

import pytest

from azahar_mcp.debug.rpc_client import AzaharRpc


@pytest.mark.parametrize("version", [1, 2])
def test_reads_memory_with_current_and_legacy_rpc(version):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as emulator:
        emulator.bind(("127.0.0.1", 0))
        emulator.settimeout(2)

        def serve():
            while True:
                packet, peer = emulator.recvfrom(1024)
                request_version, request_id, operation, _ = struct.unpack_from("<IIII", packet)
                data = b""
                if request_version == version:
                    if operation == 3:
                        start, count = struct.unpack_from("<II", packet, 16)
                        data = struct.pack("<IIQ8s", 1, 42, 1, b"probe") if start == 0 and count else bytes(4)
                    elif operation == 1:
                        data = struct.pack("<I", 123)
                emulator.sendto(
                    struct.pack("<IIII", request_version, request_id, operation, len(data)) + data,
                    peer,
                )
                if operation == 1:
                    return

        worker = Thread(target=serve, daemon=True)
        worker.start()
        rpc = AzaharRpc(port=emulator.getsockname()[1], timeout=0.1, retries=0)
        try:
            assert rpc.read_u32(0x100000) == 123
        finally:
            rpc.close()
            worker.join(timeout=2.5)
