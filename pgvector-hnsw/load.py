"""pgvector load recipe (called by ./load). Environment per docs/contracts.md section 4.

1. One transaction: CREATE TABLE, then COPY ... (FORMAT BINARY, FREEZE) of every shard. With the server's
   wal_level = minimal a table created in the same transaction writes no WAL (it is fsynced at commit),
   and FREEZE writes the rows already frozen and all-visible, so no VACUUM is owed afterwards.
2. ANALYZE.
3. The HNSW index, built with every core (VB_INDEX_BUILD_WORKERS parallel workers plus the leader) and
   maintenance_work_mem from the size's index block. What the graph stores is VB_INDEX_TYPE:
     vector   the float32 column emb itself (vector_ip_ops)
     halfvec  emb_h halfvec(dims), a stored generated column emb::halfvec(dims) (halfvec_ip_ops): 16 bits a dimension
     bit      emb_b bit(dims), a stored generated column binary_quantize(emb)::bit(dims) (bit_hamming_ops): 1 bit a
              dimension, queried with a rerank against the float32 column
   The generated column is stored inline (STORAGE PLAIN), as pgvector's README advises: Postgres evaluates the
   ORDER BY distance again for every row the index scan returns, and on an expression index over emb that
   means de-TOASTing the 4 KB float32 vector of every result. The float32 emb stays out of line in TOAST, read
   only by the exact queries and by the rerank.
4. A B-tree on every column a filter case uses, the shape pgvector's README recommends for filtering.
5. ANALYZE again (expression statistics for the new index), CHECKPOINT, row count check.

VB_INDEX_INLINE=false indexes the expression itself (emb::halfvec(dims), binary_quantize(emb)::bit(dims))
instead of a stored column: the row stays small (the 247M choice, where the table's main fork has to stay in RAM),
and the ORDER BY re-evaluation de-TOASTs the float32 vector of each returned row, which the rerank reads anyway.

VB_INDEX_PARTITIONS=N (> 1) range-partitions the table on id into N partitions of consecutive rows, one HNSW
graph each (a single 247M graph needs ~200 GB of build memory). Each partition is created and filled in its own
transaction (COPY FREEZE, no WAL), up to VB_LOAD_PARALLEL partitions at once, then attached to the parent;
graphs are built VB_INDEX_BUILD_CONCURRENCY at a time, VB_INDEX_BUILD_WORKERS workers each; the B-trees are
partitioned indexes on the parent.

Phases reported: ingest, index (HNSW), btree, settle. VB_LOAD_LIMIT_ROWS loads only the first N rows (pilot).
"""

from __future__ import annotations

import json
import os
import struct
import sys
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import psycopg
import pyarrow.parquet as pq

PORT = int(os.environ.get("VB_PORT", "5501"))
METRIC = os.environ.get("VECTORBENCH_METRIC", "ip")
DIMS = int(os.environ["VECTORBENCH_DIMS"])
DSDIR = Path(os.environ["VECTORBENCH_DATASET_DIR"])
REL = os.environ.get("VB_INDEX_RELATION", "items")
TYPE = os.environ.get("VB_INDEX_TYPE", "halfvec")
M = int(os.environ.get("VB_INDEX_M", "16"))
EFC = int(os.environ.get("VB_INDEX_EF_CONSTRUCTION", "64"))
BUILD_WORKERS = int(os.environ.get("VB_INDEX_BUILD_WORKERS", str(max(1, (os.cpu_count() or 2) - 1))))
MWM = os.environ.get("VB_INDEX_MAINTENANCE_WORK_MEM", "8GB")
CONVERTERS = int(os.environ.get("VB_LOAD_WORKERS", "16"))
INLINE = os.environ.get("VB_INDEX_INLINE", "true").lower() in ("1", "true", "yes")
PARTITIONS = int(os.environ.get("VB_INDEX_PARTITIONS", "1") or 1)
LOAD_PARALLEL = int(os.environ.get("VB_LOAD_PARALLEL", str(min(PARTITIONS, 8))) or 1)
BUILD_CONCURRENCY = int(os.environ.get("VB_INDEX_BUILD_CONCURRENCY", "1") or 1)
# Autovacuum off while loading, and a VACUUM of every table as part of the load (247M). COPY FREEZE leaves the
# main heap all-visible but not the TOAST pages, so the first vacuum of a table rewrites every TOAST page once;
# left to autovacuum it would start in the middle of the index builds (it did, and ran the pilot out of memory)
# or of the queries. The VACUUM runs beside the graph builds, on the other end of the partition list.
AUTOVACUUM = os.environ.get("VB_INDEX_AUTOVACUUM", "true").lower() in ("1", "true", "yes")
SETTLE_VACUUM = os.environ.get("VB_INDEX_VACUUM", "false").lower() in ("1", "true", "yes")
LIMIT_ROWS = int(os.environ.get("VB_LOAD_LIMIT_ROWS", "0") or 0)
BTREE_COLUMNS = ["cat10", "cat100", "cat1000", "num", "cluster", "lang"]
PG_EPOCH = 946684800  # 2000-01-01T00:00:00Z, the zero of Postgres' binary timestamp

# Distance operator class per metric and stored type (the queries use <#> for ip, <-> for l2).
OPCLASS = {
    ("ip", "vector"): "vector_ip_ops", ("l2", "vector"): "vector_l2_ops",
    ("ip", "halfvec"): "halfvec_ip_ops", ("l2", "halfvec"): "halfvec_l2_ops",
    ("ip", "bit"): "bit_hamming_ops", ("l2", "bit"): "bit_hamming_ops",
}
# Bits per dimension of what the graph stores, in the spelling vectorbench compare reads.
QUANT = {"vector": "none", "halfvec": "fp16", "bit": "binary"}

COLUMNS = ["id", "cat10", "cat100", "cat1000", "num", "ts", "cluster", "emb", "lang", "title"]


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def connect(autocommit: bool = True) -> psycopg.Connection:
    return psycopg.connect(host="127.0.0.1", port=PORT, user="postgres", dbname="postgres", autocommit=autocommit)


def index_column() -> tuple[str, str]:
    """(indexed column or expression, the column DDL) for VB_INDEX_TYPE; the DDL is empty when the index is on emb
    itself or, with VB_INDEX_INLINE=false, on an expression of it."""
    if not INLINE and TYPE == "halfvec":
        return f"(emb::halfvec({DIMS}))", ""
    if not INLINE and TYPE == "bit":
        return f"(binary_quantize(emb)::bit({DIMS}))", ""
    if TYPE == "vector":
        return "emb", ""
    if TYPE == "halfvec":
        return "emb_h", f", emb_h halfvec({DIMS}) STORAGE PLAIN GENERATED ALWAYS AS (emb::halfvec({DIMS})) STORED"
    if TYPE == "bit":
        return "emb_b", f", emb_b bit({DIMS}) STORAGE PLAIN GENERATED ALWAYS AS (binary_quantize(emb)::bit({DIMS})) STORED"
    raise SystemExit(f"unknown VB_INDEX_TYPE={TYPE!r} (vector | halfvec | bit)")


# ---------------------------------------------------------------- COPY BINARY encoding (worker processes)

def fixed_dtype(dims: int) -> np.dtype:
    """One row's fixed-width prefix in COPY BINARY: field count, then (length, value) per column up to and
    including the vector, all big-endian. The vector is pgvector's binary form: int16 dim, int16 unused, float4s."""
    return np.dtype([
        ("nf", ">i2"),
        ("l_id", ">i4"), ("id", ">i8"),
        ("l_c10", ">i4"), ("c10", ">i2"),
        ("l_c100", ">i4"), ("c100", ">i2"),
        ("l_c1000", ">i4"), ("c1000", ">i2"),
        ("l_num", ">i4"), ("num", ">i4"),
        ("l_ts", ">i4"), ("ts", ">i8"),
        ("l_cl", ">i4"), ("cl", ">i2"),
        ("l_emb", ">i4"), ("dim", ">i2"), ("unused", ">i2"), ("emb", ">f4", (dims,)),
    ])


def encode_shard(task: tuple) -> tuple:
    """task: (path, dims, start, stop) -- rows [start, stop) of one dataset file (stop 0 = to the end).
    Returns (COPY BINARY rows, row count, min id, max id)."""
    path, dims, start, stop = task
    t = pq.read_table(path, columns=["id", "emb", "cat10", "cat100", "cat1000", "num", "ts", "cluster", "lang", "title"])
    if start or (stop and stop < t.num_rows):
        t = t.slice(start, (stop or t.num_rows) - start)
    n = t.num_rows
    rec = np.empty(n, dtype=fixed_dtype(dims))
    rec["nf"] = len(COLUMNS)
    rec["l_id"], rec["id"] = 8, t.column("id").to_numpy()
    rec["l_c10"], rec["c10"] = 2, t.column("cat10").to_numpy()
    rec["l_c100"], rec["c100"] = 2, t.column("cat100").to_numpy()
    rec["l_c1000"], rec["c1000"] = 2, t.column("cat1000").to_numpy()
    rec["l_num"], rec["num"] = 4, t.column("num").to_numpy()
    secs = t.column("ts").cast("int64").to_numpy()
    rec["l_ts"], rec["ts"] = 8, (secs - PG_EPOCH) * 1_000_000
    rec["l_cl"], rec["cl"] = 2, t.column("cluster").to_numpy()
    rec["l_emb"], rec["dim"], rec["unused"] = 4 + 4 * dims, dims, 0
    rec["emb"] = t.column("emb").combine_chunks().values.to_numpy(zero_copy_only=False).reshape(n, dims)
    fixed = rec.tobytes()
    size = rec.dtype.itemsize
    langs = [s.encode() for s in t.column("lang").to_pylist()]
    titles = [(s or "").encode() for s in t.column("title").to_pylist()]
    out = bytearray()
    pack = struct.Struct(">i").pack
    for i in range(n):
        out += fixed[i * size:(i + 1) * size]
        out += pack(len(langs[i]))
        out += langs[i]
        out += pack(len(titles[i]))
        out += titles[i]
    ids = rec["id"]
    return bytes(out), n, int(ids.min()), int(ids.max())


COPY_HEADER = b"PGCOPY\n\xff\r\n\x00" + struct.pack(">ii", 0, 0)
COPY_TRAILER = struct.pack(">h", -1)


# ---------------------------------------------------------------- build progress (a second connection)

class Progress(threading.Thread):
    """Logs pg_stat_progress_create_index once a minute while an index builds."""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.stop = threading.Event()

    def run(self) -> None:
        try:
            with connect() as c:
                while not self.stop.wait(60):
                    for r in c.execute(
                            "SELECT relid::regclass, index_relid::regclass, phase, tuples_done, tuples_total, "
                            "blocks_done, blocks_total FROM pg_stat_progress_create_index").fetchall():
                        log(f"progress: {r[1]} phase={r[2]!r} tuples={r[3]}/{r[4]} blocks={r[5]}/{r[6]}")
        except Exception as e:  # monitoring only; never fail the load over it
            log(f"progress monitor stopped: {e}")


def row_slices(shards: list[tuple[str, int]], total: int, parts: int) -> list[list[tuple[str, int, int, int]]]:
    """Split the first `total` rows of the dataset stream into `parts` runs of consecutive rows, as encoder tasks."""
    bounds = [total * i // parts for i in range(parts + 1)]
    out: list[list[tuple[str, int, int, int]]] = [[] for _ in range(parts)]
    pos = 0
    for path, rows in shards:
        lo, hi = pos, min(pos + rows, total)
        for i in range(parts):
            a, b = max(lo, bounds[i]), min(hi, bounds[i + 1])
            if a < b:
                out[i].append((path, DIMS, a - pos, b - pos))
        pos += rows
        if pos >= total:
            break
    return out


def copy_tasks(cur, table: str, tasks: list, pool: ProcessPoolExecutor, window: int, tag: str, t0: float) -> tuple[int, int, int]:
    """Stream the encoded tasks, in order, into one COPY (FORMAT BINARY, FREEZE). Returns (rows, min id, max id)."""
    loaded, lo, hi = 0, None, None
    with cur.copy(f"COPY {table} ({', '.join(COLUMNS)}) FROM STDIN WITH (FORMAT BINARY, FREEZE)") as cp:
        cp.write(COPY_HEADER)
        pending = [pool.submit(encode_shard, tasks[i]) for i in range(min(window, len(tasks)))]
        nxt = len(pending)
        for i in range(len(tasks)):
            buf, n, a, b = pending[i].result()
            pending[i] = None  # type: ignore[call-overload]
            if nxt < len(tasks):
                pending.append(pool.submit(encode_shard, tasks[nxt]))
                nxt += 1
            cp.write(buf)
            loaded += n
            lo = a if lo is None else min(lo, a)
            hi = b if hi is None else max(hi, b)
            if (i + 1) % 10 == 0 or i + 1 == len(tasks):
                el = time.perf_counter() - t0
                log(f"{tag}copied {i + 1}/{len(tasks)} slices: {loaded} rows, {el:.0f}s, {loaded / el:.0f} rows/s")
        cp.write(COPY_TRAILER)
    return loaded, lo, hi


def table_ddl(name: str, col_ddl: str, suffix: str = "") -> str:
    """The table, or with a suffix the partitioned parent; with autovacuum off while loading, on the tables that hold rows."""
    opts = "" if AUTOVACUUM or suffix else " WITH (autovacuum_enabled = false, toast.autovacuum_enabled = false)"
    return (f"CREATE TABLE {name} (id BIGINT NOT NULL, cat10 SMALLINT, cat100 SMALLINT, cat1000 SMALLINT, num INTEGER, "
            f"ts TIMESTAMP, cluster SMALLINT, lang TEXT, title TEXT, emb vector({DIMS}){col_ddl}){suffix}{opts}")


def load_partition(args: tuple) -> tuple[int, int, int]:
    """One partition, in a worker process: CREATE TABLE and COPY FREEZE in one transaction (no WAL)."""
    name, col_ddl, tasks, converters, t0 = args
    conn = connect(autocommit=False)
    with conn.cursor() as cur, ProcessPoolExecutor(max_workers=converters) as pool:
        cur.execute(table_ddl(name, col_ddl))
        res = copy_tasks(cur, name, tasks, pool, max(2, converters), f"{name}: ", t0)
    conn.commit()
    conn.close()
    log(f"{name}: committed ({time.perf_counter() - t0:.0f}s)")
    return res


def build_hnsw(c: psycopg.Connection, table: str, index: str, target: str, opclass: str, workers: int) -> str:
    """One graph. plan_create_index_workers caps the worker count by table size (log3 of the heap) unless the
    table's parallel_workers says otherwise, so it is set for the build only."""
    ddl = f"CREATE INDEX {index} ON {table} USING hnsw ({target} {opclass}) WITH (m = {M}, ef_construction = {EFC})"
    c.execute(f"SET maintenance_work_mem = '{MWM}'")
    c.execute(f"SET max_parallel_maintenance_workers = {workers}")
    c.execute(f"ALTER TABLE {table} SET (parallel_workers = {workers})")
    log(f"DDL: {ddl}  (maintenance_work_mem={MWM}, workers={workers})")
    t = time.perf_counter()
    c.execute(ddl)
    c.execute(f"ALTER TABLE {table} RESET (parallel_workers)")
    log(f"{index} built in {time.perf_counter() - t:.0f}s")
    return ddl


def main() -> int:
    manifest = json.loads((DSDIR / "manifest.json").read_text())
    shards = [(str(DSDIR / s["path"]), int(s["rows"])) for s in manifest["shards"]]
    expect = min(manifest["rows"], LIMIT_ROWS) if LIMIT_ROWS else manifest["rows"]

    phases: dict[str, float] = {}
    opclass = OPCLASS[(METRIC, TYPE)]
    target, col_ddl = index_column()
    parts = [f"{REL}_p{i}" for i in range(PARTITIONS)] if PARTITIONS > 1 else [REL]

    with connect() as c:
        c.execute("CREATE EXTENSION IF NOT EXISTS vector")
        c.execute(f"DROP TABLE IF EXISTS {REL} CASCADE")
        for name in parts:
            if name != REL:
                c.execute(f"DROP TABLE IF EXISTS {name}")

    # 1. Ingest: every table is created and filled in one transaction, so it skips WAL and FREEZE applies.
    t0 = time.perf_counter()
    slices = row_slices(shards, expect, len(parts))
    if PARTITIONS == 1:
        conn = connect(autocommit=False)
        with conn.cursor() as cur, ProcessPoolExecutor(max_workers=CONVERTERS) as pool:
            cur.execute(table_ddl(REL, col_ddl))
            copy_tasks(cur, REL, slices[0], pool, max(2, CONVERTERS * 2), "", t0)
        conn.commit()
        conn.close()
    else:
        with connect() as c:
            c.execute(table_ddl(REL, col_ddl, " PARTITION BY RANGE (id)"))
        per = max(2, CONVERTERS // LOAD_PARALLEL)
        ctx = __import__("multiprocessing").get_context("spawn")
        with ProcessPoolExecutor(max_workers=LOAD_PARALLEL, mp_context=ctx) as outer:
            ranges = list(outer.map(load_partition, [(name, col_ddl, slices[i], per, t0) for i, name in enumerate(parts)]))
        with connect() as c:
            prev_hi = None
            for name, (_n, lo, hi) in zip(parts, ranges):
                if prev_hi is not None and lo <= prev_hi:
                    log(f"ERROR: {name} ids start at {lo}, the partition before ends at {prev_hi}")
                    return 1
                c.execute(f"ALTER TABLE {REL} ATTACH PARTITION {name} FOR VALUES FROM ({lo}) TO ({hi + 1})")
                prev_hi = hi
            log(f"attached {len(parts)} partitions: " + ", ".join(f"{n}=[{lo},{hi}]" for n, (_c, lo, hi) in zip(parts, ranges)))
    phases["ingest"] = time.perf_counter() - t0
    log(f"ingest done in {phases['ingest']:.0f}s")

    errors: list[BaseException] = []
    with connect() as c:
        c.add_notice_handler(lambda d: log(f"NOTICE: {d.message_primary} {d.message_detail or ''}"))
        t1 = time.perf_counter()
        c.execute(f"ANALYZE {REL}")
        phases["analyze"] = time.perf_counter() - t1

        # 3. HNSW: one graph per table, BUILD_CONCURRENCY graphs at a time; the settle VACUUM beside them.
        prog = Progress()
        prog.start()
        t2 = time.perf_counter()
        ddls: list[str] = []
        vac_seconds: list[float] = []

        def vacuumer() -> None:
            try:
                with connect() as v:
                    v.execute("SET maintenance_work_mem = '1GB'")
                    for name in reversed(parts):
                        tv = time.perf_counter()
                        v.execute(f"VACUUM {name}")
                        vac_seconds.append(time.perf_counter() - tv)
                        log(f"VACUUM {name} done in {vac_seconds[-1]:.0f}s")
            except BaseException as e:  # noqa: BLE001 -- reported after the join
                errors.append(e)

        vac = threading.Thread(target=vacuumer) if SETTLE_VACUUM else None
        if vac:
            vac.start()
        if len(parts) == 1:
            ddls.append(build_hnsw(c, REL, f"{REL}_emb_hnsw", target, opclass, BUILD_WORKERS))
        else:
            queue = list(parts)
            lock = threading.Lock()

            def builder() -> None:
                try:
                    with connect() as b:
                        b.add_notice_handler(lambda d: log(f"NOTICE: {d.message_primary} {d.message_detail or ''}"))
                        while True:
                            with lock:
                                if not queue:
                                    return
                                name = queue.pop(0)
                            ddls.append(build_hnsw(b, name, f"{name}_emb_hnsw", target, opclass, BUILD_WORKERS))
                except BaseException as e:  # noqa: BLE001 -- reported after the join
                    errors.append(e)

            ths = [threading.Thread(target=builder) for _ in range(min(BUILD_CONCURRENCY, len(parts)))]
            for th in ths:
                th.start()
            for th in ths:
                th.join()
        phases["index"] = time.perf_counter() - t2
        log(f"HNSW indexes built in {phases['index']:.0f}s")
        if vac:
            tw = time.perf_counter()
            vac.join()
            phases["vacuum"] = time.perf_counter() - tw  # what the VACUUM took beyond the builds
            log(f"settle VACUUM: {sum(vac_seconds):.0f}s in all, {phases['vacuum']:.0f}s after the last graph")
        if errors:
            log(f"ERROR: {errors}")
            return 1

        # 4. B-trees for the filter columns, a few at a time, each with its own parallel workers. On a
        # partitioned table each one is a partitioned index, built partition by partition.
        t3 = time.perf_counter()
        per = max(1, BUILD_WORKERS // len(BTREE_COLUMNS))

        def btree(col: str) -> None:
            try:
                with connect() as b:
                    b.execute("SET maintenance_work_mem = '4GB'")
                    b.execute(f"SET max_parallel_maintenance_workers = {per}")
                    b.execute(f"CREATE INDEX {REL}_{col} ON {REL} ({col})")
            except BaseException as e:  # noqa: BLE001 -- reported after the join
                errors.append(e)

        threads = [threading.Thread(target=btree, args=(col,)) for col in BTREE_COLUMNS]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        if PARTITIONS == 1:
            c.execute(f"ALTER TABLE {REL} RESET (parallel_workers)")
        phases["btree"] = time.perf_counter() - t3
        prog.stop.set()
        log(f"B-tree indexes built in {phases['btree']:.0f}s")

        # 5. Settle: statistics for the expression index, autovacuum back to its default, a checkpoint, the row count.
        t4 = time.perf_counter()
        c.execute(f"ANALYZE {REL}")
        if not AUTOVACUUM:
            for name in parts:
                c.execute(f"ALTER TABLE {name} RESET (autovacuum_enabled, toast.autovacuum_enabled)")
        c.execute("CHECKPOINT")
        phases["settle"] = time.perf_counter() - t4

        rows = int(c.execute(f"SELECT count(*) FROM {REL}").fetchone()[0])
        if rows != expect:
            log(f"ERROR: {REL} has {rows} rows, dataset has {expect}")
            return 1
        missing = [col for col in BTREE_COLUMNS
                   if c.execute("SELECT to_regclass(%s)", (f"{REL}_{col}",)).fetchone()[0] is None]
        if missing:
            log(f"ERROR: B-tree indexes missing: {missing}")
            return 1

        def size(q: str) -> int:
            return int(c.execute(q).fetchone()[0] or 0)

        names = ", ".join(f"'{n}'" for n in parts)
        hnsw_bytes = size(f"SELECT sum(pg_relation_size(i.indexrelid)) FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid "
                          f"JOIN pg_am a ON a.oid = x.relam WHERE i.indrelid IN (SELECT oid FROM pg_class WHERE relname IN ({names})) "
                          f"AND a.amname = 'hnsw'")
        info = {
            "rows": rows,
            "segments": len(parts),
            "partitions": PARTITIONS,
            "index_bytes": hnsw_bytes,
            "table_bytes": size(f"SELECT sum(pg_table_size(oid)) FROM pg_class WHERE relname IN ({names})"),
            "main_fork_bytes": size(f"SELECT sum(pg_relation_size(oid)) FROM pg_class WHERE relname IN ({names})"),
            "btree_bytes": size(f"SELECT sum(pg_relation_size(i.indexrelid)) FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid "
                                f"JOIN pg_am a ON a.oid = x.relam WHERE i.indrelid IN (SELECT oid FROM pg_class WHERE relname IN ({names})) "
                                f"AND a.amname = 'btree'"),
            "ddl": ddls[0] if len(ddls) == 1 else sorted(ddls),
            "vector_columns": f"emb vector({DIMS}){col_ddl}",
            "server": c.execute("SHOW server_version").fetchone()[0],
            "pgvector": c.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'").fetchone()[0],
            "index": {"kind": "hnsw", "type": TYPE, "quant": QUANT[TYPE], "metric": METRIC, "m": M,
                      "ef_construction": EFC, "opclass": opclass, "build_workers": BUILD_WORKERS,
                      "maintenance_work_mem": MWM, "inline": INLINE, "partitions": PARTITIONS,
                      "build_concurrency": BUILD_CONCURRENCY, "autovacuum_while_loading": AUTOVACUUM,
                      "settle_vacuum": SETTLE_VACUUM},
            "vacuum_seconds": round(sum(vac_seconds), 1) if vac_seconds else None,
        }
    if errors:
        log(f"ERROR: {errors}")
        return 1
    print("VECTORBENCH_PHASES=" + json.dumps({k: round(v, 3) for k, v in phases.items()}), flush=True)
    print("VECTORBENCH_INFO=" + json.dumps(info), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
