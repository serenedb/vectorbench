# Shared by the LanceDB scripts: defaults and the container's environment.
: "${VB_PORT:=5510}"
: "${VB_CONTAINER:=vectorbench-lancedb-ivf-quant}"
: "${VB_IMAGE:=vectorbench/lancedb:0.42.1}"
: "${VB_CACHE_GIB:=64}"
: "${VECTORBENCH_STORAGE:=local}"
: "${VECTORBENCH_CPUSET:=}"
: "${VECTORBENCH_MEMORY:=}"

# The interpreter of the host-side helpers (ctl.py needs only the standard library).
host_python() {
    local python=${VECTORBENCH_PYTHON:-}
    if [[ -z "$python" ]]; then
        if [[ -x ../.venv/bin/python ]]; then python=../.venv/bin/python; else python=python3; fi
    fi
    echo "$python"
}

# `-e NAME=value` for every VECTORBENCH_* and VB_* variable but the host paths, which the container sees
# at /engine and /dataset; shared by the engine (docker run) and the load (docker exec).
container_env() {
    local name
    while IFS= read -r name; do
        case "$name" in
            VECTORBENCH_ENGINE_DIR|VECTORBENCH_DATASET_DIR|VECTORBENCH_DATA_DIR|VECTORBENCH_PYTHON) ;;
            *) printf '%s\0' -e "$name=${!name}" ;;
        esac
    done < <(compgen -e | grep -E '^(VECTORBENCH_|VB_)' | sort)
    printf '%s\0' -e VECTORBENCH_ENGINE_DIR=/engine -e VECTORBENCH_DATASET_DIR=/dataset -e HOME=/tmp -e LANCE_LOG=warn
}
