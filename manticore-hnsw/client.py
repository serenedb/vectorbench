"""VectorBench client for the Manticore Search HNSW participant (docs/contracts.md section 7).

A block is the text of queries.sql for one group with the ladder knobs substituted: statements separated by
`;`, all but the last run once per point on the connection, the last is the query. Placeholders bound here per
query: $q (the vector as Manticore's literal `(f1,...,fn)`), $k, $v $lo $hi $v2 (integers), $s (a quoted
string).

Two transports for the same SQL, chosen by `protocol` in settings.yml `connection`:
- `mysql`: the MySQL wire protocol through pymysql, Manticore's main SQL interface;
- `http`: POST /sql?mode=raw over one kept-alive connection, the answer parsed with orjson.
Manticore has no binary form of a vector parameter (a prepared statement's ?VEC? pastes the text back into the
query), so both send the vector as text; orjson writes float32 values in their shortest exact form.

Document ids are the dataset id + 1, because Manticore reserves id 0; `search` returns them shifted back."""

from __future__ import annotations

import http.client
import json
import re
from dataclasses import dataclass
from typing import Any

import numpy as np
import orjson

PLACEHOLDER_RE = re.compile(r"\$(q|k|v2|v|lo|hi|s)(?![A-Za-z0-9_])")
KNN_OPTS_RE = re.compile(r"knn\s*\(\s*(\w+)\s*,\s*\$q\s*,\s*\{([^}]*)\}\s*\)", re.I)


@dataclass(frozen=True)
class Handle:
    setup: list[str]
    parts: list[tuple[bytes, str | None]]   # literal text, then the placeholder after it (None at the end)
    query: str


def vector_literal(vec: np.ndarray) -> bytes:
    raw = orjson.dumps(np.ascontiguousarray(vec, dtype=np.float32), option=orjson.OPT_SERIALIZE_NUMPY)
    return b"(" + raw[1:-1] + b")"


def quote(s: Any) -> bytes:
    text = str(s).replace("\\", "\\\\").replace("'", "\\'")
    return ("'" + text + "'").encode()


def _int(v: Any) -> bytes:
    return str(int(v.item() if isinstance(v, np.generic) else v)).encode()


class Client:
    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        self.host = str(cfg.get("host", "127.0.0.1"))
        self.port = int(cfg.get("port", 9306))
        self.http_port = int(cfg.get("http_port", 9308))
        self.protocol = str(cfg.get("protocol", "mysql")).lower()
        if self.protocol not in ("mysql", "http"):
            raise ValueError(f"connection.protocol must be mysql or http, not {self.protocol!r}")
        self.timeout = float(cfg.get("timeout", 3600))
        self.conn: Any = None          # pymysql connection (mysql) or http.client connection (http)
        self.cur: Any = None
        self._explain_conn: Any = None

    # ------------------------------------------------------------------ connections
    def _mysql(self):
        import pymysql
        return pymysql.connect(host=self.host, port=self.port, user="", password="", database="",
                               charset="utf8mb4", autocommit=True, connect_timeout=30,
                               read_timeout=self.timeout, write_timeout=self.timeout)

    def connect(self) -> None:
        if self.protocol == "mysql":
            self.conn = self._mysql()
            self.cur = self.conn.cursor()
        else:
            self.conn = http.client.HTTPConnection(self.host, self.http_port, timeout=self.timeout)
            self.conn.connect()

    # ------------------------------------------------------------------ groups
    def prepare_group(self, block: str) -> Handle:
        stmts = [s.strip() for s in block.split(";") if s.strip()]
        if not stmts:
            raise ValueError("empty block")
        setup, query = stmts[:-1], stmts[-1]
        if setup and self.protocol == "http":
            # Each HTTP request is its own session; a SET would not reach the query.
            raise ValueError("setup statements need protocol mysql")
        for stmt in setup:
            self.cur.execute(stmt)
        parts: list[tuple[bytes, str | None]] = []
        pos = 0
        for m in PLACEHOLDER_RE.finditer(query):
            parts.append((query[pos:m.start()].encode(), m.group(1)))
            pos = m.end()
        parts.append((query[pos:].encode(), None))
        return Handle(setup=setup, parts=parts, query=query)

    def _render(self, handle: Handle, vec: np.ndarray, k: int, args: dict[str, Any]) -> bytes:
        out: list[bytes] = []
        for literal, name in handle.parts:
            out.append(literal)
            if name is None:
                continue
            if name == "q":
                out.append(vector_literal(vec))
            elif name == "k":
                out.append(_int(k))
            elif name == "s":
                out.append(quote(args["s"]))
            else:
                out.append(_int(args[name]))
        return b"".join(out)

    # ------------------------------------------------------------------ queries
    def _http_sql(self, sql: bytes) -> list[dict[str, Any]]:
        headers = {"Content-Type": "text/plain", "Content-Length": str(len(sql))}
        try:
            self.conn.request("POST", "/sql?mode=raw", sql, headers)
            resp = self.conn.getresponse()
            data = resp.read()
        except (http.client.HTTPException, OSError):
            # A kept-alive connection the server closed: reconnect once and retry.
            self.connect()
            self.conn.request("POST", "/sql?mode=raw", sql, headers)
            resp = self.conn.getresponse()
            data = resp.read()
        if resp.status != 200:
            raise RuntimeError(f"manticore {resp.status}: {data[:400].decode(errors='replace')}")
        out = orjson.loads(data)
        first = out[0] if isinstance(out, list) else out
        if first.get("error"):
            raise RuntimeError(f"manticore: {first['error']}")
        return first.get("data") or []

    def _mysql_rows(self, sql: bytes) -> tuple:
        import pymysql
        try:
            self.cur.execute(sql)
        except (pymysql.err.OperationalError, pymysql.err.InterfaceError) as e:
            # Only a dropped connection is retried (2006 gone away, 2013 lost, 0 closed); query errors surface.
            code = e.args[0] if e.args else None
            if code not in (0, 2006, 2013):
                raise
            self.connect()
            self.cur.execute(sql)
        return self.cur.fetchall()

    def search(self, handle: Handle, vec: np.ndarray, k: int, args: dict[str, Any]) -> list[int]:
        sql = self._render(handle, vec, k, args)
        if self.protocol == "mysql":
            return [int(r[0]) - 1 for r in self._mysql_rows(sql)]
        return [int(r["id"]) - 1 for r in self._http_sql(sql)]

    def explain(self, handle: Handle, vec: np.ndarray, k: int, args: dict[str, Any]) -> str:
        """The knn() options, then walk=hnsw when any disk chunk walked its graph (DEBUG META counts the graph's
        distance computations) or walk=scan when every chunk scored the rows directly, then SHOW META.
        The KNN iterator does not name itself in SHOW META's `index` line, so the counter is the evidence."""
        if self._explain_conn is None:
            self._explain_conn = self.conn if self.protocol == "mysql" else self._mysql()
        cur = self._explain_conn.cursor()
        for stmt in handle.setup:
            cur.execute(stmt)
        cur.execute("SET profiling=1")
        try:
            cur.execute(self._render(handle, vec, k, args))
            cur.fetchall()
            cur.execute("SHOW META")
            meta = {str(r[0]): str(r[1]) for r in cur.fetchall() if len(r) >= 2}
            cur.execute("DEBUG META")
            debug = {str(r[0]): str(r[1]) for r in cur.fetchall() if len(r) >= 2}
        finally:
            cur.execute("SET profiling=0")
        computations = int(float(debug.get("knn_distance_computations", "0") or 0))
        m = KNN_OPTS_RE.search(handle.query)
        knn = f"knn({m.group(1)}, {{{' '.join(m.group(2).split())}}})" if m else "no knn()"
        keep = {key: meta[key] for key in ("total", "total_found", "time", "index") if key in meta}
        return (f"{knn} walk={'hnsw' if computations > 0 else 'scan'} "
                f"knn_distance_computations={computations} debug={json.dumps(debug, sort_keys=True)} "
                f"meta={json.dumps(keep, sort_keys=True)}")

    def close(self) -> None:
        for c in (self._explain_conn, self.conn):
            if c is not None:
                try:
                    c.close()
                except Exception:
                    pass
        self.conn = self.cur = self._explain_conn = None
