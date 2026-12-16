# Shared by the pgvector participant scripts. Sourced, not executed.
# Environment comes from the driver (docs/contracts.md section 4); defaults keep the scripts usable by hand.
: "${VB_PORT:=5501}"
: "${VB_CONTAINER:=vectorbench-pgvector-hnsw}"
: "${VB_IMAGE:=pgvector/pgvector:0.8.7-pg18-trixie}"
: "${VECTORBENCH_ENGINE_DIR:=${PWD}/pg_data}"
: "${VECTORBENCH_DATASET_DIR:=}"
: "${VECTORBENCH_CPUSET:=}"
: "${VECTORBENCH_MEMORY:=}"
# Server memory per dataset size, from the size's `index` block (settings.yml).
: "${VB_INDEX_SHARED_BUFFERS:=8GB}"
: "${VB_INDEX_MAINTENANCE_WORK_MEM:=8GB}"
: "${VB_INDEX_WORK_MEM:=64MB}"
: "${VB_INDEX_EFFECTIVE_CACHE_SIZE:=128GB}"
# What startup reads into shared_buffers before the engine counts as up: `all` (table, TOAST and every
# index), `heap` (the table without its TOAST, and every index), `hot` (the table without its TOAST, its HNSW
# index and its TOAST index) or `index` (the HNSW index only).
: "${VB_INDEX_PREWARM:=all}"
: "${VB_INDEX_RELATION:=items}"

PY="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/.venv/bin/python"
[[ -x "$PY" ]] || PY="$(command -v python3)"

PGDATA_HOST="$VECTORBENCH_ENGINE_DIR/pg"   # mounted at /var/lib/postgresql (the image's volume)
PREWARMED="$VECTORBENCH_ENGINE_DIR/prewarmed"
LOADED="$VECTORBENCH_ENGINE_DIR/loaded"   # written by ./load once a load has completed

# psql-free helpers: every SQL round trip goes through the venv's psycopg.
sql() {  # sql "<statement>" -> prints rows tab-separated
    "$PY" - "$VB_PORT" "$1" <<'PYEOF'
import sys, psycopg
port, stmt = int(sys.argv[1]), sys.argv[2]
with psycopg.connect(host="127.0.0.1", port=port, user="postgres", dbname="postgres", autocommit=True) as c:
    cur = c.execute(stmt)
    if cur.description:
        for row in cur.fetchall():
            print("\t".join("" if v is None else str(v) for v in row))
PYEOF
}

engine_answers() {  # exit 0 iff a trivial query works
    "$PY" - "$VB_PORT" <<'PYEOF' >/dev/null 2>&1
import sys, psycopg
with psycopg.connect(host="127.0.0.1", port=int(sys.argv[1]), user="postgres", dbname="postgres", connect_timeout=2) as c:
    c.execute("SELECT 1").fetchone()
PYEOF
}

# Read the index (and with `all` the table) into shared_buffers, then answer one vector query through the
# HNSW index. Runs in the background after ./start; ./check succeeds only once it is done, so the warm-up is
# part of the measured startup, as SereneDB's first query and Elasticsearch's store.preload are.
prewarm_now() {
    "$PY" - "$VB_PORT" "$VB_INDEX_RELATION" "$VB_INDEX_PREWARM" "${VB_INDEX_ORDER:-}" <<'PYEOF'
import sys, psycopg
port, rel, what, order = int(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
with psycopg.connect(host="127.0.0.1", port=port, user="postgres", dbname="postgres", autocommit=True) as c:
    if c.execute("SELECT to_regclass(%s)", (rel,)).fetchone()[0] is None:
        sys.exit(0)  # nothing loaded yet (./load runs after the first start)
    c.execute("CREATE EXTENSION IF NOT EXISTS pg_prewarm")
    # The tables that hold rows: the partitions of a partitioned table, or the table itself.
    tables = [r[0] for r in c.execute(
        "SELECT inhrelid::regclass::text FROM pg_inherits WHERE inhparent = %s::regclass ORDER BY 1", (rel,)).fetchall()] or [rel]
    rels, first = [], []
    for t in tables:
        hnsw = [r[0] for r in c.execute(
            "SELECT i.indexrelid::regclass::text FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid "
            "JOIN pg_am m ON m.oid = x.relam WHERE i.indrelid = %s::regclass AND m.amname = 'hnsw'", (t,)).fetchall()]
        # all: the table, its TOAST (the float32 vectors) and every index; heap: the table's main fork and every
        # index; hot: the table's main fork, its HNSW index and its TOAST index (every reranked vector is looked up
        # in it); index: the HNSW index only.
        if what == "hot":
            # TOAST indexes first, the tables and graphs after: when the set is larger than shared_buffers, what
            # is read last stays, and the graphs and main forks are what every query must find in memory.
            first += [r[0] for r in c.execute(
                "SELECT i.indexrelid::regclass::text FROM pg_index i JOIN pg_class tc ON tc.reltoastrelid = i.indrelid "
                "WHERE tc.oid = %s::regclass", (t,)).fetchall()]
            rels.append(t)
            rels += hnsw
        if what in ("all", "heap"):
            rels.append(t)
            rels += [r[0] for r in c.execute(
                "SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = %s::regclass", (t,)).fetchall()]
        if what == "all":
            rels += [r[0] for r in c.execute(
                "SELECT reltoastrelid::regclass::text FROM pg_class WHERE oid = %s::regclass AND reltoastrelid <> 0 "
                "UNION ALL SELECT i.indexrelid::regclass::text FROM pg_index i JOIN pg_class tc ON tc.reltoastrelid = i.indrelid "
                "WHERE tc.oid = %s::regclass", (t, t)).fetchall()]
        if what == "index":
            rels += hnsw
    for r in first + rels:
        n = c.execute("SELECT pg_prewarm(%s::regclass)", (r,)).fetchone()[0]
        print(f"prewarmed {r}: {n} blocks", flush=True)
    if order:  # one query through the HNSW index, written with the size's own ORDER BY ($q = a stored vector)
        q = f"(SELECT emb FROM {rel} LIMIT 1)"
        c.execute("SET hnsw.ef_search = 40")
        c.execute(f"SELECT id FROM {rel} ORDER BY {order.replace('$q', q)} LIMIT 10").fetchall()
        print("first query done", flush=True)
PYEOF
}

prewarm() {
    rm -f "$PREWARMED"
    (
        for _ in $(seq 1 36000); do engine_answers && break; sleep 0.2; done
        prewarm_now >>"$VECTORBENCH_ENGINE_DIR/prewarm.log" 2>&1 || true
        touch "$PREWARMED"
    ) </dev/null >/dev/null 2>&1 &
}

port_taken() {  # exit 0 iff something is already listening on VB_PORT
    "$PY" - "$VB_PORT" <<'PYEOF'
import socket, sys
s = socket.socket()
s.settimeout(1)
sys.exit(0 if s.connect_ex(("127.0.0.1", int(sys.argv[1]))) == 0 else 1)
PYEOF
}

refuse_foreign_port() {
    port_taken || return 0
    echo "port $VB_PORT is already in use by a process this script did not start;" >&2
    echo "  stop it (or set VB_PORT) before starting $VB_CONTAINER" >&2
    exit 1
}
