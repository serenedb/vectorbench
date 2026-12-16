# Shared by the Manticore participant scripts. Sourced, not executed.
# Environment comes from the driver (docs/contracts.md section 4); defaults keep the scripts usable by hand.
: "${VB_PORT:=9306}"          # MySQL protocol
: "${VB_HTTP_PORT:=9308}"     # HTTP JSON
: "${VB_HOST:=127.0.0.1}"
: "${VB_CONTAINER:=vectorbench-manticore-hnsw}"
: "${VB_IMAGE:=manticoresearch/manticore:32.1.3}"
: "${VB_NET_WORKERS:=1}"      # searchd net_workers (its default)
: "${VB_INDEX_TABLE:=items}"
: "${VECTORBENCH_ENGINE_DIR:=${PWD}/manticore_data}"
: "${VECTORBENCH_DIMS:=1024}"
: "${VECTORBENCH_CPUSET:=}"
: "${VECTORBENCH_MEMORY:=}"

PY="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/.venv/bin/python"
[[ -x "$PY" ]] || PY="$(command -v python3)"

PREWARMED="$VECTORBENCH_ENGINE_DIR/prewarmed"
CONF="$VECTORBENCH_ENGINE_DIR/manticore.conf"

# sql_http "<statement>": one statement over HTTP /sql?mode=raw; prints the JSON answer, fails on an error.
sql_http() {
    curl -sf --max-time "${2:-10}" -X POST -H 'Content-Type: text/plain' \
        "http://${VB_HOST}:${VB_HTTP_PORT}/sql?mode=raw" --data-binary "$1"
}

engine_answers() {
    sql_http "SHOW STATUS LIKE 'uptime'" 5 >/dev/null 2>&1
}

# The first vector query: run once the server answers, and only when a table was loaded. The graphs are read
# when searchd opens the table, so startup ends when this query answers, not when the port opens.
first_query() {
    local vec
    vec=$(yes 0.03125 | head -n "$VECTORBENCH_DIMS" | paste -sd, -)
    sql_http "SELECT id FROM ${VB_INDEX_TABLE} WHERE knn(emb, (${vec}), {ef=10}) LIMIT 10" 600 >/dev/null 2>&1
}

prewarm() {
    rm -f "$PREWARMED"
    (
        for _ in $(seq 1 360000); do engine_answers && break; sleep 0.1; done
        if [[ -e "$VECTORBENCH_ENGINE_DIR/data/${VB_INDEX_TABLE}" ]]; then
            # searchd may answer before it has opened the table; retry until the vector query itself answers.
            for _ in $(seq 1 72000); do first_query && break; sleep 0.1; done
        fi
        touch "$PREWARMED"
    ) </dev/null >/dev/null 2>&1 &
}

port_taken() {  # exit 0 iff something already listens on the MySQL or HTTP port
    "$PY" - "$VB_HOST" "$VB_PORT" "$VB_HTTP_PORT" <<'PYEOF'
import socket, sys
host = sys.argv[1]
for port in sys.argv[2:]:
    s = socket.socket(); s.settimeout(1)
    if s.connect_ex((host, int(port))) == 0:
        sys.exit(0)
sys.exit(1)
PYEOF
}

# A port held by an engine this script did not start would make ./check answer from the wrong server and
# ./load drop and recreate a table there. Refuse instead.
refuse_foreign_port() {
    port_taken || return 0
    echo "port $VB_PORT or $VB_HTTP_PORT is already in use by a process this script did not start;" >&2
    echo "  stop it (or set VB_PORT / VB_HTTP_PORT) before starting $VB_CONTAINER" >&2
    exit 1
}

cpu_count() {  # CPUs the engine may use: the cpuset when capped, else every CPU of the host
    if [[ -n "$VECTORBENCH_CPUSET" ]]; then
        "$PY" - "$VECTORBENCH_CPUSET" <<'PYEOF'
import sys
n = 0
for part in sys.argv[1].split(","):
    lo, _, hi = part.partition("-")
    n += (int(hi) - int(lo) + 1) if hi else 1
print(n)
PYEOF
    else
        nproc --all
    fi
}

# searchd configuration, mounted at /vectorbench/manticore.conf. Not under /etc/manticoresearch: the image's
# entrypoint chowns everything there, which fails on a read-only mount and stops the container.
write_conf() {
    local cpus threads_line=""
    cpus=$(cpu_count)
    [[ -n "$VECTORBENCH_CPUSET" ]] && threads_line="    threads = ${cpus}"
    cat > "$CONF" <<CONFEOF
searchd {
    listen = ${VB_HOST}:${VB_PORT}:mysql41
    listen = ${VB_HOST}:${VB_HTTP_PORT}:http
    data_dir = /var/lib/manticore
    pid_file = /run/manticore/searchd.pid
    log = /var/log/manticore/searchd.log
    # Buddy (the PHP sidecar for commands searchd does not implement) is not needed here: off.
    buddy_path =
    # The load sets the chunk count itself (8, like the other engines' segments); no background merges.
    auto_optimize = 0
    # Graph builds on every CPU (the default caps them at 4 workers).
    knn_parallel_build = ${cpus}
    net_workers = ${VB_NET_WORKERS}
    # A client connection idles between groups for as long as eviction and explain take.
    client_timeout = 24h
${threads_line}
}
CONFEOF
    chmod 644 "$CONF"
}
