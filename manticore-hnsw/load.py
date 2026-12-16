"""Load a prepared dataset into Manticore Search and settle it into the configured number of disk chunks.

Manticore keeps new rows in a RAM chunk and builds a disk chunk, with its own HNSW graph, when the RAM chunk is
flushed; merging chunks later (OPTIMIZE) rebuilds the merged chunk's graph from scratch. So the recipe cuts the
rows into `flushes` equal slices, inserts one slice, flushes it as a disk chunk, and repeats; when `flushes` is
above `segments` it then merges down to `segments` chunks. At 10M `flushes` = `segments` = 8 and nothing merges;
at 247M a slice of one eighth would not fit in RAM twice over (the RAM chunk's own segment merges copy it), so the
load flushes 32 slices and merges them to 8.

Parameters come from VB_INDEX_<KEY> (settings.yml): table, quant, m, ef_construction, segments, flushes,
rt_mem_limit. Rows go in as multi-row INSERTs over the MySQL protocol (VB_BULK_DOCS rows per statement, VB_LOAD_WORKERS
processes, 10,000-row jobs). VB_LOAD_LIMIT_ROWS loads only the first N rows.

Prints the two load tags of docs/contracts.md section 4 on stdout."""

from __future__ import annotations

import json
import multiprocessing as mp
import os
import time
from dataclasses import asdict, dataclass

import numpy as np
import orjson
import pyarrow as pa
import pyarrow.parquet as pq
import pymysql

HOST = os.environ.get("VB_HOST", "127.0.0.1")
PORT = int(os.environ.get("VB_PORT", "9306"))
DATASET_DIR = os.environ["VECTORBENCH_DATASET_DIR"]
DIMS = int(os.environ["VECTORBENCH_DIMS"])
METRIC = os.environ.get("VECTORBENCH_METRIC", "ip").lower()
BULK_DOCS = int(os.environ.get("VB_BULK_DOCS", "1000") or 1000)
WORKERS = int(os.environ.get("VB_LOAD_WORKERS", "32") or 32)
LIMIT_ROWS = int(os.environ.get("VB_LOAD_LIMIT_ROWS", "0") or 0)
SETTLE_POLLS = 6  # consecutive 5-second polls with an unchanged chunk count and no merge running
SIMILARITY = {"ip": "ip", "l2": "l2", "cosine": "cosine"}


def log(msg: str) -> None:
    print(msg, flush=True)


def env_str(name: str, default: str) -> str:
    v = os.environ.get(name)
    return v if v not in (None, "") else default


@dataclass
class IndexConfig:
    table: str
    quant: str
    m: int
    ef_construction: int
    segments: int
    flushes: int
    rt_mem_limit: str

    @staticmethod
    def from_env() -> "IndexConfig":
        segments = int(env_str("VB_INDEX_SEGMENTS", "8"))
        return IndexConfig(
            table=env_str("VB_INDEX_TABLE", "items"),
            quant=env_str("VB_INDEX_QUANT", "8bit").lower(),
            m=int(env_str("VB_INDEX_M", "16")),
            ef_construction=int(env_str("VB_INDEX_EF_CONSTRUCTION", "256")),
            segments=segments,
            flushes=int(env_str("VB_INDEX_FLUSHES", str(segments))),
            rt_mem_limit=env_str("VB_INDEX_RT_MEM_LIMIT", "32G"),
        )


def control():
    # No read timeout: FLUSH RAMCHUNK builds a graph before it answers.
    return pymysql.connect(host=HOST, port=PORT, user="", password="", database="", charset="utf8mb4",
                           autocommit=True, connect_timeout=30, read_timeout=None, write_timeout=None)


def run(conn, stmt: str) -> list[tuple]:
    with conn.cursor() as cur:
        cur.execute(stmt)
        return list(cur.fetchall() or [])


def status(conn, table: str) -> dict[str, str]:
    return {str(r[0]): str(r[1]) for r in run(conn, f"SHOW TABLE {table} STATUS") if len(r) >= 2}


def ddl(cfg: IndexConfig) -> str:
    # The attributes every engine keeps (docs/contracts.md section 2), row-wise: a filter in the graph walk reads
    # them per candidate. The vector is columnar and kept out of the docstore (fast_fetch 0): row-wise it would
    # share the blob file with lang and title, so every lang filter check would read a page of vectors, and
    # searchd's default preread of blob files would read all of them at startup.
    vector = (f"emb float_vector knn_type='hnsw' knn_dims='{DIMS}' hnsw_similarity='{SIMILARITY[METRIC]}' "
              f"hnsw_m='{cfg.m}' hnsw_ef_construction='{cfg.ef_construction}' quantization='{cfg.quant}' "
              f"engine='columnar' fast_fetch='0'")
    if cfg.quant in ("", "none"):
        vector = vector.replace(f" quantization='{cfg.quant}'", "")
    # binlog off for the load (rows are durable once flushed into disk chunks); the RAM chunk is flushed only by
    # the recipe, never by the write or search timeouts; optimize_cutoff keeps any merge at `segments` chunks.
    return (f"CREATE TABLE {cfg.table} (cat10 int, cat100 int, cat1000 int, num int, `cluster` int, ts timestamp, "
            f"lang string, title string, {vector}) binlog='0' rt_mem_limit='{cfg.rt_mem_limit}' "
            f"optimize_cutoff='{cfg.segments}' diskchunk_flush_write_timeout='-1' "
            f"diskchunk_flush_search_timeout='-1'")


def shards() -> list[tuple[str, int]]:
    base = os.path.join(DATASET_DIR, "base")
    paths = sorted(os.path.join(base, f) for f in os.listdir(base) if f.endswith(".parquet"))
    return [(p, pq.ParquetFile(p).metadata.num_rows) for p in paths]


def plan_slices(files: list[tuple[str, int]], total: int, flushes: int) -> list[list[tuple[str, int, int]]]:
    """`flushes` slices of equal row counts, each a list of (file, first row, end row) jobs."""
    bounds = [round(i * total / flushes) for i in range(flushes + 1)]
    slices: list[list[tuple[str, int, int]]] = []
    for lo, hi in zip(bounds, bounds[1:]):
        jobs, start = [], 0
        for path, n in files:
            a, b = max(lo, start), min(hi, start + n)
            if a < b:
                jobs.append((path, a - start, b - start))
            start += n
        slices.append(jobs)
    return slices


TABLE = env_str("VB_INDEX_TABLE", "items")
JOB_ROWS = 10000  # rows per worker job: one parquet row group of the prepared shards
COLUMNS = "id, cat10, cat100, cat1000, num, `cluster`, ts, lang, title, emb"


def split_jobs(jobs: list[tuple[str, int, int]]) -> list[tuple[str, int, int]]:
    """Cut (file, first, end) ranges into JOB_ROWS pieces so every worker has work within one slice."""
    out = []
    for path, a, b in jobs:
        for s in range(a, b, JOB_ROWS):
            out.append((path, s, min(b, s + JOB_ROWS)))
    return out


def read_rows(path: str, a: int, b: int) -> pa.Table:
    """Rows [a, b) of a parquet file, reading only the row groups that hold them."""
    pf = pq.ParquetFile(path)
    groups, start, first = [], 0, None
    for g in range(pf.metadata.num_row_groups):
        n = pf.metadata.row_group(g).num_rows
        if start + n > a and start < b:
            groups.append(g)
            first = start if first is None else first
        start += n
    return pf.read_row_groups(groups).slice(a - first, b - a)


def sql_string(s: str) -> str:
    return "'" + s.replace("\\", "\\\\").replace("'", "\\'") + "'"


def ingest_job(job: tuple[str, int, int]) -> int:
    """Insert rows [a, b) of one parquet file with multi-row INSERTs over a MySQL connection of its own.

    SQL rather than the HTTP /bulk endpoint: Manticore took 0.19 s for an INSERT of 1,000 rows and 0.87 s for
    the same rows as /bulk NDJSON, the difference being the JSON parse of the vectors."""
    path, a, b = job
    t = read_rows(path, a, b)
    ids = t.column("id").to_pylist()
    ints = [t.column(c).to_pylist() for c in ("cat10", "cat100", "cat1000", "num", "cluster")]
    ts = t.column("ts").cast(pa.int64()).to_pylist()
    lang = t.column("lang").to_pylist()
    title = t.column("title").to_pylist()
    emb = np.asarray(t.column("emb").combine_chunks().flatten().to_numpy(zero_copy_only=False),
                     dtype=np.float32).reshape(len(t), DIMS)
    conn = control()
    head = f"INSERT INTO {TABLE} ({COLUMNS}) VALUES ".encode()
    with conn.cursor() as cur:
        for s in range(0, len(t), BULK_DOCS):
            rows = []
            for i in range(s, min(s + BULK_DOCS, len(t))):
                # Manticore reserves document id 0: the dataset id is stored + 1 and client.py shifts it back.
                attrs = ",".join(str(col[i]) for col in ints)
                vec = orjson.dumps(emb[i], option=orjson.OPT_SERIALIZE_NUMPY)
                rows.append(f"({ids[i] + 1},{attrs},{ts[i]},{sql_string(lang[i])},{sql_string(title[i])},(".encode()
                            + vec[1:-1] + b"))")
            cur.execute(head + b",".join(rows))
    conn.close()
    return len(t)


def wait_chunks(conn, cfg: IndexConfig, want, label: str) -> dict[str, str]:
    """Poll until `want(status)` holds and no merge runs; log progress every minute."""
    t0, last_log = time.perf_counter(), 0.0
    while True:
        st = status(conn, cfg.table)
        if want(st) and st.get("optimizing", "0") in ("0", ""):
            return st
        if time.perf_counter() - last_log >= 60:
            last_log = time.perf_counter()
            log(f"  {label}: disk_chunks={st.get('disk_chunks')} optimizing={st.get('optimizing')} "
                f"ram_bytes={st.get('ram_bytes')} {last_log - t0:.0f}s")
        time.sleep(5)


def main() -> None:
    cfg = IndexConfig.from_env()
    if cfg.flushes < cfg.segments:
        raise SystemExit(f"flushes ({cfg.flushes}) must be at least segments ({cfg.segments})")
    conn = control()
    phases = {"ddl": 0.0, "ingest": 0.0, "index": 0.0, "compaction": 0.0}

    t = time.perf_counter()
    run(conn, f"DROP TABLE IF EXISTS {cfg.table}")
    statement = ddl(cfg)
    run(conn, statement)
    phases["ddl"] = time.perf_counter() - t
    log(statement)

    files = shards()
    total = sum(n for _, n in files)
    if LIMIT_ROWS:
        total = min(total, LIMIT_ROWS)
    slices = plan_slices(files, total, cfg.flushes)
    log(f"{total} rows in {cfg.flushes} slices of ~{total // cfg.flushes}, {WORKERS} workers, {BULK_DOCS} docs per request")

    rows = 0
    with mp.get_context("spawn").Pool(WORKERS) as pool:
        for i, jobs in enumerate(slices):
            t = time.perf_counter()
            for n in pool.imap_unordered(ingest_job, split_jobs(jobs)):
                rows += n
            took = time.perf_counter() - t
            phases["ingest"] += took
            t = time.perf_counter()
            run(conn, f"FLUSH RAMCHUNK {cfg.table}")
            wait_chunks(conn, cfg, lambda st, n=i + 1: int(st.get("disk_chunks", "0")) >= n, f"flush {i + 1}")
            phases["index"] += time.perf_counter() - t
            log(f"slice {i + 1}/{cfg.flushes}: {rows} rows, insert {took:.1f}s, flush {time.perf_counter() - t:.1f}s")

    t = time.perf_counter()
    if cfg.flushes > cfg.segments:
        run(conn, f"OPTIMIZE TABLE {cfg.table} OPTION cutoff={cfg.segments}")
        wait_chunks(conn, cfg, lambda st: int(st.get("disk_chunks", "0")) <= cfg.segments, "optimize")
    # Settle: the chunk count stays put and no merge runs for SETTLE_POLLS polls in a row.
    last, stable = None, 0
    while stable < SETTLE_POLLS:
        time.sleep(5)
        st = status(conn, cfg.table)
        chunks = st.get("disk_chunks")
        stable = stable + 1 if (chunks == last and st.get("optimizing", "0") in ("0", "")) else 0
        last = chunks
    phases["compaction"] = time.perf_counter() - t

    st = status(conn, cfg.table)
    chunks = int(st.get("disk_chunks", "0"))
    count = int(run(conn, f"SELECT COUNT(*) FROM {cfg.table}")[0][0])
    log(f"settled: {json.dumps(st, sort_keys=True)}")
    if count != rows:
        raise SystemExit(f"inserted {rows} rows but the table holds {count}")
    if chunks != cfg.segments:
        raise SystemExit(f"wanted {cfg.segments} disk chunks, the table has {chunks}")

    print("VECTORBENCH_PHASES=" + json.dumps({k: round(v, 3) for k, v in phases.items()}))
    print("VECTORBENCH_INFO=" + json.dumps({
        "rows": count, "segments": chunks, "index_bytes": int(st.get("disk_bytes", "0") or 0),
        "ram_bytes": int(st.get("ram_bytes", "0") or 0),
        "index": asdict(cfg) | {"dims": DIMS, "metric": METRIC}, "ddl": statement}))


if __name__ == "__main__":
    main()
