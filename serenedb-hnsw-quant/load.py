"""SereneDB load recipe (called by ./load). Environment per docs/contracts.md section 4.

Index parameters come from VB_INDEX_<KEY> (the resolved `index` block). Three recipes, chosen by
VB_INDEX_STORAGE:

  search  CREATE TABLE ... WITH (storage = 'search'); CREATE INDEX on the empty table; INSERT every
          shard through the index, so rows live in the index. Query relation: items.
  view    CREATE VIEW items over read_parquet(shards); CREATE INDEX on the view (synchronous build,
          no table copy). Query relation: items_vec.
  table   CREATE TABLE (transactional); CREATE INDEX as a secondary index; INSERT. Query relation:
          items.

SereneDB 26.12 made every table a search table: `storage = 'search'` is refused and REFRESH_* became
FLUSH_*, so on 26.12 and later `search` and `table` are the same CREATE TABLE, flushed with FLUSH_TABLE.
The server's version() decides, so the published 26.11 builds still reproduce.

s3 storage (VECTORBENCH_STORAGE=s3, docs/contracts.md section 18): the store's keys go into a
persistent secret scoped to the bucket prefix the driver hands this participant, a tablespace is created
there and made the default, so the table, its inverted index with the vector index, or the index on the
view, keep their files in the bucket. The settle also waits until every upload and cleanup is done.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import psycopg
from psycopg import sql

PORT = int(os.environ.get("VB_PORT", "5499"))
KIND = os.environ.get("VB_INDEX_KIND", "ivf")
METRIC = os.environ.get("VECTORBENCH_METRIC", "ip")
DIMS = int(os.environ["VECTORBENCH_DIMS"])
DSDIR = Path(os.environ["VECTORBENCH_DATASET_DIR"])
QUANT = os.environ.get("VB_INDEX_QUANT", "sq8")
POSTING = os.environ.get("VB_INDEX_POSTING_SIZE")
SAMPLE = os.environ.get("VB_INDEX_SAMPLE_FACTOR")
M = os.environ.get("VB_INDEX_M")
EFC = os.environ.get("VB_INDEX_EF_CONSTRUCTION")
STORAGE = os.environ.get("VB_INDEX_STORAGE", "search")
SEGMENTS = os.environ.get("VB_INDEX_SEGMENTS")
# compression=false stores the index's raw vectors uncompressed: rerank and exact reads skip the codec
# at the price of disk (index option of both opclasses).
COMPRESSION = os.environ.get("VB_INDEX_COMPRESSION")
NB_BITS = os.environ.get("VB_INDEX_NB_BITS")
QUERY_BITS = os.environ.get("VB_INDEX_QUERY_BITS")
PQ_M = os.environ.get("VB_INDEX_PQ_M")
THREADS = int(os.environ.get("VB_INDEX_THREADS") or (os.cpu_count() or 8))
S3 = os.environ.get("VECTORBENCH_STORAGE", "local") == "s3"
TABLESPACE = "vectorbench_s3"
# Filled in by main() from the server's version(): 26.12 and later flush with FLUSH_*.
FLUSH = {"table": "REFRESH_TABLE", "index": "REFRESH_INDEX"}
# sdb_metrics keys a search table's index by the table oid, a secondary or view index by the index oid.
METRIC_REL = "items" if STORAGE == "search" else "items_vec"
STABLE_POLLS = 5  # consecutive 2-second polls with an unchanged segment count and idle compaction
POLL_S = 2.0
COLUMNS = ["id", "cat10", "cat100", "cat1000", "num", "ts", "cluster", "lang", "title"]
KEY_COLUMNS = ["id", "cat10", "cat100", "cat1000", "num", "cluster", "lang"]


def log(msg: str) -> None:
    print(msg, flush=True)


def pause_hook() -> float:
    """Run VB_LOAD_PAUSE_HOOK between the ingest and the final compaction; the driver leaves its time
    out of the load time (the `pause` phase)."""
    cmd = os.environ.get("VB_LOAD_PAUSE_HOOK", "").strip()
    if not cmd:
        return 0.0
    log(f"pause hook: {cmd}")
    t = time.perf_counter()
    subprocess.run(cmd, shell=True, check=False)
    return time.perf_counter() - t


def connect() -> psycopg.Connection:
    return psycopg.connect(host="127.0.0.1", port=PORT, user="postgres", dbname="postgres", autocommit=True)


def opclass() -> str:
    opts = [f"metric = '{METRIC}'", f"quant = '{QUANT}'"]
    if NB_BITS:
        opts.append(f"nb_bits = {float(NB_BITS):g}")
    if QUERY_BITS:
        opts.append(f"query_bits = {int(QUERY_BITS)}")
    if PQ_M:
        opts.append(f"pq_m = {int(PQ_M)}")
    if COMPRESSION is not None:
        opts.append(f"compression = {'true' if str(COMPRESSION).lower() in ('1', 'true', 'yes') else 'false'}")
    if KIND == "hnsw":
        if M:
            opts.append(f"m = {int(M)}")
        if EFC:
            opts.append(f"ef_construction = {int(EFC)}")
        return f"hnsw ({', '.join(opts)})"
    return f"ivf ({', '.join(opts)})"


def metric_value(cur: psycopg.Cursor, name: str, rel: str) -> int | None:
    cur.execute(f"SELECT value FROM sdb_metrics WHERE metric = %s AND relation_id = '{rel}'::regclass::BIGINT", (name,))
    row = cur.fetchone()
    return int(row[0]) if row else None


def gauge(cur: psycopg.Cursor, name: str) -> int:
    cur.execute("SELECT value FROM sdb_metrics WHERE metric = %s AND relation_id IS NULL", (name,))
    row = cur.fetchone()
    return int(row[0]) if row else 0


def sql_list(paths: list[str]) -> str:
    return "[" + ", ".join("'" + p.replace("'", "''") + "'" for p in paths) + "]"


def server_version(cur: psycopg.Cursor) -> tuple[int, int] | None:
    cur.execute("SELECT version()")
    m = re.search(r"SereneDB (\d+)\.(\d+)", str(cur.fetchone()[0]))
    return (int(m.group(1)), int(m.group(2))) if m else None


def create_s3_tablespace(cur: psycopg.Cursor) -> str:
    """The store's keys as a persistent secret scoped to this participant's prefix (the server reads
    and writes the files in the background, outside any session), and a tablespace there. The keys
    come from the environment, never from a command line."""
    endpoint = os.environ["VECTORBENCH_S3_ENDPOINT"]
    location = f"s3://{os.environ['VECTORBENCH_S3_BUCKET']}/{os.environ['VECTORBENCH_S3_PREFIX']}"
    lit = sql.Literal
    cur.execute(sql.SQL(
        "CREATE OR REPLACE PERSISTENT SECRET vectorbench_s3 (TYPE S3, KEY_ID {}, SECRET {}, REGION {}, "
        "ENDPOINT {}, URL_STYLE {}, USE_SSL {}, SCOPE {})").format(
        lit(os.environ["VECTORBENCH_S3_ACCESS_KEY_ID"]), lit(os.environ["VECTORBENCH_S3_SECRET_ACCESS_KEY"]),
        lit(os.environ.get("VECTORBENCH_S3_REGION") or "us-east-1"), lit(endpoint.split("://", 1)[-1]),
        lit(os.environ.get("VECTORBENCH_S3_URL_STYLE") or "path"),
        sql.SQL("true" if endpoint.startswith("https://") else "false"), lit(location)))
    cur.execute(sql.SQL("CREATE TABLESPACE {} LOCATION {}").format(sql.Identifier(TABLESPACE), lit(location)))
    cur.execute(f"SET default_tablespace = {TABLESPACE}")
    return location


def refresh(cur: psycopg.Cursor) -> None:
    if STORAGE == "view":
        if FLUSH["index"] == "REFRESH_INDEX":  # an index on a view has nothing to flush on 26.12
            cur.execute("VACUUM (REFRESH_INDEX) items_vec")
    else:
        cur.execute(f"VACUUM ({FLUSH['table']}) items")


def background_work(cur: psycopg.Cursor) -> int:
    """Uploads to the object store and cleanup still in flight, which a load on s3 waits out."""
    cur.execute("SELECT coalesce(sum(value), 0)::BIGINT FROM sdb_metrics WHERE metric IN "
                "('index_uploads_pending', 'cleanup_active', 'cleanup_pending')")
    return int(cur.fetchone()[0])


def compact(cur: psycopg.Cursor) -> None:
    if STORAGE == "search":
        cur.execute("ALTER TABLE items SET (compaction_interval = 0)")
    else:
        cur.execute("ALTER INDEX items_vec SET (compaction_interval = 0)")
    idle = 0
    while idle < STABLE_POLLS:
        time.sleep(POLL_S)
        busy = gauge(cur, "compaction_active") + gauge(cur, "compaction_pending")
        idle = idle + 1 if busy == 0 else 0
        log(f"drain: compaction_busy={busy} idle={idle}/{STABLE_POLLS}")
    # Pin the segment count. Every engine searches every segment with the full
    # beam and unions the results, so a one-segment index and an eight-segment
    # one are different amounts of work at the same nominal ef -- the count has
    # to be matched across participants or the comparison is not one.
    if SEGMENTS:
        cur.execute(f"SET sdb_compact_target_segments = {int(SEGMENTS)}")
    if STORAGE == "view":
        cur.execute("VACUUM (COMPACT_INDEX) items_vec")
    else:
        cur.execute("VACUUM (COMPACT_TABLE) items")


def main() -> int:
    manifest = json.loads((DSDIR / "manifest.json").read_text())
    shards = [str(DSDIR / s["path"]) for s in manifest["shards"]]
    phases: dict[str, float] = {}
    columns_ddl = (
        f"id BIGINT, cat10 SMALLINT, cat100 SMALLINT, cat1000 SMALLINT, num INTEGER, "
        f"ts TIMESTAMP, cluster SMALLINT, lang TEXT, title TEXT, emb FLOAT[{DIMS}]"
    )
    select_cols = ", ".join(COLUMNS) + f", emb::FLOAT[{DIMS}] AS emb"
    with connect() as conn:
        cur = conn.cursor()
        version = server_version(cur)
        new_ddl = version is None or version >= (26, 12)
        if new_ddl:
            FLUSH.update(table="FLUSH_TABLE", index="FLUSH_INDEX")
        cur.execute(f"SET threads = {THREADS}")
        if KIND == "ivf":
            if POSTING:
                cur.execute(f"SET sdb_ivf_posting_size = {int(POSTING)}")
            if SAMPLE:
                cur.execute(f"SET sdb_ivf_sample_factor = {float(SAMPLE)}")
        t0 = time.perf_counter()
        cur.execute("DROP INDEX IF EXISTS items_vec")
        cur.execute("DROP TABLE IF EXISTS items")
        cur.execute("DROP VIEW IF EXISTS items CASCADE")
        location = create_s3_tablespace(cur) if S3 else None
        if location:
            log(f"tablespace {TABLESPACE}: {location}")
        keys = ", ".join(KEY_COLUMNS)
        if STORAGE == "search":
            cur.execute(f"CREATE TABLE items ({columns_ddl})" + ("" if new_ddl else " WITH (storage = 'search')"))
            ddl = f"CREATE INDEX items_vec ON items USING inverted({keys}, emb {opclass()})"
        elif STORAGE == "view":
            cur.execute(f"CREATE VIEW items AS SELECT {select_cols} FROM read_parquet({sql_list(shards)})")
            ddl = (
                f"CREATE INDEX items_vec ON items USING inverted({keys}, emb {opclass()}) "
                f"INCLUDE (id)"
            )
        elif STORAGE == "table":
            cur.execute(f"CREATE TABLE items ({columns_ddl})")
            ddl = f"CREATE INDEX items_vec ON items USING inverted({keys}, emb {opclass()})"
        else:
            log(f"ERROR: unknown VB_INDEX_STORAGE={STORAGE!r} (search | view | table)")
            return 2
        log(f"DDL: {ddl}")
        if STORAGE == "view":
            # the build is synchronous: the timer around CREATE INDEX is the whole ingest+index cost
            t1 = time.perf_counter()
            cur.execute(ddl)
            phases["index"] = time.perf_counter() - t1
        else:
            cur.execute(ddl)
            phases["ddl"] = time.perf_counter() - t0
            t1 = time.perf_counter()
            for i, shard in enumerate(shards):
                cur.execute(f"INSERT INTO items SELECT {select_cols} FROM read_parquet(%s)", (shard,))
                log(f"ingested shard {i + 1}/{len(shards)} ({time.perf_counter() - t1:.0f}s)")
            phases["ingest"] = time.perf_counter() - t1
        refresh(cur)
        pause = pause_hook()
        if pause:
            phases["pause"] = pause

        t2 = time.perf_counter()
        compact(cur)
        stable = 0
        last = None
        while stable < STABLE_POLLS:
            time.sleep(POLL_S)
            refresh(cur)
            seg = metric_value(cur, "num_segments", METRIC_REL)
            busy = gauge(cur, "compaction_active") + gauge(cur, "compaction_pending") + (background_work(cur) if S3 else 0)
            if seg == last and busy == 0:
                stable += 1
            else:
                stable = 0
            last = seg
            log(f"settle: segments={seg} compaction_busy={busy} stable={stable}/{STABLE_POLLS}")
        phases["compaction"] = time.perf_counter() - t2

        count_rel = "items_vec" if STORAGE == "view" else "items"
        cur.execute(f"SELECT count(*) FROM {count_rel}")
        rows = int(cur.fetchone()[0])
        if rows != manifest["rows"]:
            log(f"ERROR: {count_rel} has {rows} rows, dataset has {manifest['rows']}")
            return 1
        info = {
            "rows": rows,
            "storage": STORAGE,
            "tablespace": location,
            "segments": metric_value(cur, "num_segments", METRIC_REL),
            "files": metric_value(cur, "num_files", METRIC_REL),
            "index_bytes": metric_value(cur, "index_size", METRIC_REL),
            "ddl": ddl,
            # The build, structurally as well as in the DDL string, so a comparison can check that
            # both sides built the same index instead of trusting the settings files to agree.
            "index": {
                "kind": KIND, "metric": METRIC, "quant": QUANT,
                "nb_bits": float(NB_BITS) if NB_BITS else None,
                "query_bits": int(QUERY_BITS) if QUERY_BITS else None,
                "pq_m": int(PQ_M) if PQ_M else None,
                "m": int(M) if M else None,
                "ef_construction": int(EFC) if EFC else None,
                "compression": str(COMPRESSION).lower() in ("1", "true", "yes"),
                "storage": STORAGE,
            },
        }
    print("VECTORBENCH_PHASES=" + json.dumps({k: round(v, 3) for k, v in phases.items()}), flush=True)
    print("VECTORBENCH_INFO=" + json.dumps(info), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
