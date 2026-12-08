"""The LanceDB engine: one process that embeds LanceDB OSS and answers every client over a socket.

LanceDB OSS is a library. Opened in each client process it would keep one cache per client and read
the data once per client, where a server engine reads it once; so the participant's engine is this
process, in its own container like every other engine, and the clients are thin. It uses LanceDB's
async API on one event loop: a query's work runs on LanceDB's own threads, the loop only frames
requests.

Protocol (TCP, little-endian), one request at a time per connection:
  request  u32 header length, u32 body length, JSON header, body
  response u8 status (0 ok, 1 error), u32 length, payload
ops: search (body: float32 vector; payload: int64 ids in rank order), explain (payload: plan text),
check (a vector query through the index; "empty" before the first load), version, reset (forget the
open table, after a load).
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import struct

import lancedb
import numpy as np

from lanceconf import COLUMN, TABLE, location, metric

REQ = struct.Struct("<II")
RESP = struct.Struct("<BI")


class Engine:
    def __init__(self) -> None:
        self.uri, self.options = location()
        self.metric = metric()
        self.dims = int(os.environ.get("VECTORBENCH_DIMS", "0"))
        # LanceDB's caches are this process's memory: index partitions and file metadata it has read.
        # VB_CACHE_GIB bounds the index cache, the same in both storages.
        cache = int(float(os.environ.get("VB_CACHE_GIB", "64")) * 2**30)
        self.session = lancedb.Session(index_cache_size_bytes=cache)
        self.db: lancedb.AsyncConnection | None = None
        self.table: lancedb.AsyncTable | None = None
        self.lock = asyncio.Lock()

    async def open(self) -> lancedb.AsyncTable | None:
        """The table, opened on first use; None while it does not exist (before the first load)."""
        if self.table is not None:
            return self.table
        async with self.lock:
            if self.table is None:
                if self.db is None:
                    self.db = await lancedb.connect_async(self.uri, storage_options=self.options or None, session=self.session)
                try:
                    self.table = await self.db.open_table(TABLE)
                except Exception:
                    if TABLE in await self.db.table_names():
                        raise
                    return None
        return self.table

    def query(self, table: lancedb.AsyncTable, h: dict, vec: np.ndarray):
        q = (table.vector_search(vec).column(COLUMN).distance_type(self.metric)
             .limit(int(h["k"])).select(["id", "_distance"]))
        if h.get("exact"):
            q = q.bypass_vector_index()
        else:
            # The partitions searched, nearest centroid first. Only the minimum: a filtered query
            # that has not found k rows in them goes on to the next partitions (Lance's own rule),
            # so it returns k rows as SQL engines do.
            q = q.minimum_nprobes(int(h["nprobes"]))
            if int(h.get("refine") or 0) > 0:
                q = q.refine_factor(int(h["refine"]))
        if h.get("where"):
            q = q.where(h["where"])  # a prefilter: the predicate first, then the vector search
        return q

    async def handle(self, h: dict, body: bytes) -> bytes:
        op = h.get("op")
        if op in ("search", "explain"):
            table = await self.open()
            if table is None:
                raise RuntimeError(f"no table {TABLE} at {self.uri}")
            q = self.query(table, h, np.frombuffer(body, dtype="<f4"))
            if op == "explain":
                return (await q.explain_plan(verbose=True)).encode()
            ids = (await q.to_arrow()).column("id").to_numpy()
            return np.ascontiguousarray(ids, dtype="<i8").tobytes()
        if op == "check":
            table = await self.open()
            if table is None:
                return b"empty"
            vec = np.full(self.dims or 1, 1.0 if self.metric == "cosine" else 0.0, dtype=np.float32)
            await self.query(table, {"k": 1, "nprobes": 1}, vec).to_arrow()
            return b"ready"
        if op == "version":
            return lancedb.__version__.encode()
        if op == "reset":
            async with self.lock:
                self.table = self.db = None
            return b"ok"
        raise ValueError(f"unknown op {op!r}")


async def main() -> None:
    engine = Engine()

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        sock = writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            while True:
                try:
                    hl, bl = REQ.unpack(await reader.readexactly(REQ.size))
                except asyncio.IncompleteReadError:
                    break
                h = json.loads(await reader.readexactly(hl))
                body = await reader.readexactly(bl) if bl else b""
                try:
                    status, payload = 0, await engine.handle(h, body)
                except Exception as e:  # the client raises it
                    status, payload = 1, f"{type(e).__name__}: {e}".encode()
                writer.write(RESP.pack(status, len(payload)) + payload)
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    port = int(os.environ.get("VB_PORT", "5510"))
    server = await asyncio.start_server(serve, "127.0.0.1", port, reuse_address=True, backlog=1024)
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):  # PID 1 in the container: no default action
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    print(f"lancedb {lancedb.__version__} serving {engine.uri} on 127.0.0.1:{port}", flush=True)
    await stop.wait()
    # Stop listening and leave: there is nothing to flush, and waiting for the clients' connections
    # to close (Server.wait_closed) would keep a stop waiting on a client that is still connected.
    server.close()


if __name__ == "__main__":
    asyncio.run(main())
