#!/usr/bin/env bash
# LanceDB IVF entrypoint: set the engine identity, hand off to ../lib/benchmark.sh from this directory
# so the adapter scripts (./install, ./start, ...) resolve engine-local.
set -e

export ENGINE_NAME="LanceDB IVF"
export ENGINE_TAGS='["Rust","LanceDB"]'

cd "$(dirname "$0")"
exec ../lib/benchmark.sh "$@"
