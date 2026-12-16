#!/usr/bin/env bash
# pgvector HNSW participant entry: set the engine identity and hand off to ../lib/benchmark.sh.
set -euo pipefail
cd "$(dirname "$0")"
export ENGINE_NAME="pgvector HNSW"
export ENGINE_TAGS='["C","PostgreSQL","pgvector","Postgres-wire"]'
exec ../lib/benchmark.sh "$@"
