"""VectorBench client for the LanceDB IVF participant (docs/contracts.md section 7).

The engine is server.py, one process embedding LanceDB; this client frames requests to it. A block is
one value of queries.json with the ladder knobs already substituted by the driver:
{"where": <Lance SQL predicate with $v $lo $hi $s placeholders> | null,
 "nprobes": <int>, "refine": <int>} or {"where": ..., "exact": true}."""

from __future__ import annotations

import json
import re
import socket
import struct
from typing import Any

import numpy as np

REQ = struct.Struct("<II")
RESP = struct.Struct("<BI")
PLACEHOLDER = re.compile(r"\$(v2|v|lo|hi|s)\b")


def literal(value: Any) -> str:
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    return str(int(value))


class Client:
    def __init__(self, cfg: dict[str, Any]):
        self.host = str(cfg.get("host", "127.0.0.1"))
        self.port = int(cfg.get("port", 5510))
        self.timeout = float(cfg.get("timeout", 3600))
        self.sock: socket.socket | None = None

    def connect(self) -> None:
        self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def _recv(self, n: int) -> bytes:
        assert self.sock is not None
        buf = bytearray(n)
        view, got = memoryview(buf), 0
        while got < n:
            r = self.sock.recv_into(view[got:])
            if r == 0:
                raise ConnectionError("engine closed the connection")
            got += r
        return bytes(buf)

    def _call(self, header: dict[str, Any], body: bytes = b"") -> bytes:
        assert self.sock is not None, "connect() first"
        hdr = json.dumps(header).encode()
        self.sock.sendall(REQ.pack(len(hdr), len(body)) + hdr + body)
        status, n = RESP.unpack(self._recv(RESP.size))
        payload = self._recv(n) if n else b""
        if status != 0:
            raise RuntimeError(f"lancedb: {payload.decode(errors='replace')}")
        return payload

    def prepare_group(self, block: str) -> dict[str, Any]:
        b = json.loads(block)
        if str(b.get("exact", False)).lower() == "true":
            return {"where": b.get("where"), "exact": True}
        return {"where": b.get("where"), "nprobes": int(b["nprobes"]), "refine": int(b.get("refine") or 0)}

    def _header(self, op: str, handle: dict[str, Any], k: int, args: dict[str, Any]) -> dict[str, Any]:
        h = dict(handle, op=op, k=int(k))
        if handle["where"]:
            h["where"] = PLACEHOLDER.sub(lambda m: literal(args[m.group(1)]), handle["where"])
        return h

    def search(self, handle: dict[str, Any], vec: np.ndarray, k: int, args: dict[str, Any]) -> list[int]:
        body = np.ascontiguousarray(vec, dtype="<f4").tobytes()
        return np.frombuffer(self._call(self._header("search", handle, k, args), body), dtype="<i8").tolist()

    def explain(self, handle: dict[str, Any], vec: np.ndarray, k: int, args: dict[str, Any]) -> str:
        body = np.ascontiguousarray(vec, dtype="<f4").tobytes()
        return self._call(self._header("explain", handle, k, args), body).decode()

    def close(self) -> None:
        if self.sock is not None:
            self.sock.close()
            self.sock = None
