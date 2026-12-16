"""pgvector client for VectorBench (docs/contracts.md section 7): psycopg 3, binary protocol.

The query vector travels in pgvector's own binary form (int16 dimensions, int16 unused, big-endian float4s)
typed as `vector`, so the server reads dims floats instead of parsing dims decimal strings, and a cast in the
query text (`$q::halfvec(1024)`, `binary_quantize($q)`) converts it server side the same way the stored
column is converted for the index."""

from __future__ import annotations

import re
import struct
from typing import Any

import numpy as np
import psycopg
from psycopg.adapt import Dumper
from psycopg.pq import Format as PqFormat

PARAM_RE = re.compile(r"\$(q|k|v|lo|hi|v2|s)\b")


def vector_dumper(oid: int) -> type[Dumper]:
    class NdarrayVectorBinaryDumper(Dumper):
        """A numpy float32 vector as pgvector's `vector`, encoded with numpy (no per-element boxing)."""

        format = PqFormat.BINARY

        def dump(self, obj: "np.ndarray") -> bytes:
            a = np.ascontiguousarray(obj, dtype=">f4")
            return struct.pack(">hh", a.shape[0], 0) + a.tobytes()

    NdarrayVectorBinaryDumper.oid = oid
    return NdarrayVectorBinaryDumper


class Client:
    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        self.conn: psycopg.Connection | None = None

    def connect(self) -> None:
        self.conn = psycopg.connect(
            host=self.cfg.get("host", "127.0.0.1"),
            port=int(self.cfg.get("port", 5501)),
            user=self.cfg.get("user", "postgres"),
            dbname=self.cfg.get("dbname", "postgres"),
            autocommit=True,
            prepare_threshold=0,
        )
        oid = self.conn.execute("SELECT 'vector'::regtype::oid").fetchone()[0]
        self.conn.adapters.register_dumper(np.ndarray, vector_dumper(int(oid)))

    def prepare_group(self, block: str) -> Any:
        assert self.conn is not None
        stmts = [s.strip() for s in block.split(";") if s.strip()]
        setup, query = stmts[:-1], stmts[-1]
        for s in setup:
            self.conn.execute(s)
        order: list[str] = []

        def repl(m: re.Match[str]) -> str:
            order.append(m.group(1))
            return "%s"

        return {"sql": PARAM_RE.sub(repl, query), "order": order}

    def _values(self, handle: Any, vec: np.ndarray, k: int, args: dict[str, Any]) -> list[Any]:
        out: list[Any] = []
        for name in handle["order"]:
            if name == "q":
                out.append(vec)
            elif name == "k":
                out.append(int(k))
            else:
                out.append(args[name])
        return out

    def search(self, handle: Any, vec: np.ndarray, k: int, args: dict[str, Any]) -> list[int]:
        assert self.conn is not None
        cur = self.conn.execute(handle["sql"], self._values(handle, vec, k, args), binary=True)
        return [int(r[0]) for r in cur.fetchall()]

    def explain(self, handle: Any, vec: np.ndarray, k: int, args: dict[str, Any]) -> str:
        """EXPLAIN of the per-query statement with real parameters; plan_rules check it for the HNSW index."""
        assert self.conn is not None
        cur = self.conn.execute("EXPLAIN " + handle["sql"], self._values(handle, vec, k, args))
        return "\n".join(str(r[0]) for r in cur.fetchall())

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None
