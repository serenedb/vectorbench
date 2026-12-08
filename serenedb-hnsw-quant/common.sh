# Shared by the SereneDB participant scripts. Sourced, not executed.
# Environment comes from the driver (docs/contracts.md section 4); defaults keep the scripts usable by hand.
: "${VB_PORT:=5499}"
: "${VB_CONTAINER:=vectorbench-serenedb}"
: "${VB_IMAGE:=serenedb/serenedb:26.09.1}"
# Native mode: when VB_BINARY names a `serened` executable the scripts run it directly (no docker),
# which is how a locally built server is benchmarked without building an image. No memory cap applies;
# the CPU set is applied with taskset.
: "${VB_BINARY:=}"
: "${VECTORBENCH_ENGINE_DIR:=${PWD}/serened_data}"
: "${VECTORBENCH_DATASET_DIR:=}"
: "${VECTORBENCH_CPUSET:=}"
: "${VECTORBENCH_MEMORY:=}"
# s3 storage (docs/contracts.md section 18): the table lives in a tablespace on the bucket prefix the
# driver hands over in VECTORBENCH_S3_*; the server may keep VECTORBENCH_S3_CACHE_GIB of block copies.
: "${VECTORBENCH_STORAGE:=local}"
: "${VECTORBENCH_S3_CACHE_GIB:=64}"

PY="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/.venv/bin/python"
[[ -x "$PY" ]] || PY="$(command -v python3)"

PIDFILE="$VECTORBENCH_ENGINE_DIR/serened.pid"
PREWARMED="$VECTORBENCH_ENGINE_DIR/prewarmed"

prewarm() {
    rm -f "$PREWARMED"
    (
        for _ in $(seq 1 36000); do engine_answers && break; sleep 0.2; done
        # s3: cap the server's on-disk copies of object-store blocks before anything is read.
        if [[ "$VECTORBENCH_STORAGE" == s3 ]]; then
            sql "SET GLOBAL external_file_cache_spill_size = '${VECTORBENCH_S3_CACHE_GIB}GiB'" \
                >>"$VECTORBENCH_ENGINE_DIR/prewarm.log" 2>&1 || echo "cache cap failed" >>"$VECTORBENCH_ENGINE_DIR/prewarm.log"
        fi
        first_query || true
        touch "$PREWARMED"
    ) </dev/null >/dev/null 2>&1 &
}

# Where the server keeps its files on the host: the mounted /var/lib/serenedb, or data/ natively.
server_dir() {
    if [[ -n "$VB_BINARY" ]]; then echo "$VECTORBENCH_ENGINE_DIR/data"; else echo "$VECTORBENCH_ENGINE_DIR"; fi
}

first_query() {
    "$PY" - "$VB_PORT" "${VB_INDEX_RELATION:-items}" "${VECTORBENCH_METRIC:-ip}" <<'EOF'
import sys, psycopg
port, rel, metric = int(sys.argv[1]), sys.argv[2], sys.argv[3]
op = {"ip": "<#>", "l2": "<->", "cosine": "<=>"}[metric]
with psycopg.connect(host="127.0.0.1", port=port, user="postgres", dbname="postgres", autocommit=True) as c:
    row = c.execute(f"SELECT emb FROM {rel} LIMIT 1").fetchone()
    if row:
        vec = "[" + ",".join(f"{x:.9g}" for x in row[0]) + f"]::FLOAT[{len(row[0])}]"
        c.execute(f"SELECT id FROM {rel} ORDER BY emb {op} {vec} LIMIT 10").fetchall()
EOF
}

port_taken() {  # exit 0 iff something is already listening on VB_PORT
    "$PY" - "$VB_PORT" <<'EOF'
import socket, sys
s = socket.socket()
s.settimeout(1)
sys.exit(0 if s.connect_ex(("127.0.0.1", int(sys.argv[1]))) == 0 else 1)
EOF
}

# A port held by an engine this script did not start is the worst kind of success:
# ./start returns 0, ./check answers, ./load drops and recreates `items` in whatever
# database is actually there, and every number after that describes the wrong index.
# Refuse instead.
refuse_foreign_port() {
    port_taken || return 0
    echo "port $VB_PORT is already in use by a process this script did not start;" >&2
    echo "  stop it (or set VB_PORT) before starting $VB_CONTAINER" >&2
    exit 1
}

native_pid() {  # prints the pid of a live native server, or nothing
    [[ -f "$PIDFILE" ]] || return 0
    local pid; pid="$(cat "$PIDFILE" 2>/dev/null || true)"
    [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null && echo "$pid"
    return 0
}

# psql-free helpers: every SQL round trip goes through the venv's psycopg.
sql() {  # sql "<statement>" -> prints rows tab-separated
    "$PY" - "$VB_PORT" "$1" <<'EOF'
import sys, psycopg
port, stmt = int(sys.argv[1]), sys.argv[2]
with psycopg.connect(host="127.0.0.1", port=port, user="postgres", dbname="postgres", autocommit=True) as c:
    cur = c.execute(stmt)
    if cur.description:
        for row in cur.fetchall():
            print("\t".join("" if v is None else str(v) for v in row))
EOF
}

engine_answers() {  # exit 0 iff a trivial query works
    "$PY" - "$VB_PORT" <<'EOF' >/dev/null 2>&1
import sys, psycopg
with psycopg.connect(host="127.0.0.1", port=int(sys.argv[1]), user="postgres", dbname="postgres", connect_timeout=2) as c:
    c.execute("SELECT 1").fetchone()
EOF
}
