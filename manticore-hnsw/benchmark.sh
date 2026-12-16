#!/usr/bin/env bash
set -euo pipefail
export ENGINE_NAME="Manticore Search HNSW"
export ENGINE_TAGS='["C++", "Manticore Search", "HTTP"]'
exec "$(dirname "$0")/../lib/benchmark.sh" "$@"
