"""Host-side probe of the engine (server.py), standard library only: check, version, reset.

    python -I ctl.py check|version|reset"""

from __future__ import annotations

import json
import os
import socket
import struct
import sys

REQ = struct.Struct("<II")
RESP = struct.Struct("<BI")


def recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("server closed the connection")
        buf += chunk
    return bytes(buf)


def call(op: str) -> tuple[int, bytes]:
    port = int(os.environ.get("VB_PORT", "5510"))
    with socket.create_connection(("127.0.0.1", port), timeout=1) as sock:
        # The first check opens the table and runs a query: on an object store that reads the index's
        # metadata and centroids, which is startup and may take a while.
        sock.settimeout(600)
        hdr = json.dumps({"op": op}).encode()
        sock.sendall(REQ.pack(len(hdr), 0) + hdr)
        status, n = RESP.unpack(recv_exact(sock, RESP.size))
        return status, recv_exact(sock, n)


def main() -> int:
    op = sys.argv[1] if len(sys.argv) > 1 else "check"
    try:
        status, payload = call(op)
    except OSError:
        return 1
    if status != 0:
        print(payload.decode(errors="replace"), file=sys.stderr)
        return 1
    if op != "check":
        print(payload.decode())
    return 0


if __name__ == "__main__":
    sys.exit(main())
