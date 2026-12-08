# VectorBench

A ClickBench-style benchmark of vector search in databases. Every participant publishes, for every
query, the recall/speed curve it measured point by point; the table reads one number per cell off that
curve at the recall the row asks for. Table and graph are two renderings of the same record.

Method: [docs/methodology.md](docs/methodology.md). Formats every part agrees on: [docs/contracts.md](docs/contracts.md).

## Current run: wiki-v3-1024-247m

- **Data:** the whole Cohere `wikipedia-2023-11-embed-multilingual-v3` corpus, 246,838,423 vectors in 323 languages, 1024 dims, inner product. Only the last file of each of the 7 query languages (315,583 rows) stays out, because the 10,000 queries come from there. Exact top-1000 ground truth per filter case.
- **Queries:** k=10, 100 and 1000, unfiltered and for every filter case in `datasets/wiki-v3-1024.yml`, plus the exact eq-1 row (V37) at one client. V04, exact search without a filter, is not run: one query reads about 1 TB of float vectors.
- **Participants:** `serenedb-hnsw-quant` (SereneDB 26.11.1, HNSW) and `qdrant-hnsw-quant` (Qdrant 1.20.0, HNSW), both with 2-bit `tq` codes. One build each: m=16, ef_construction=256, 8 segments (Qdrant ends at 9). Codes and graphs stay in RAM; the 1 TB of float vectors stays on disk uncompressed, so every rescore reads them from EBS. Qdrant keeps its payload indexes on disk and builds no per-value graphs (`payload_m` 0). Its index phase ran with `mmap_advice` sequential and 4 optimization threads, because the defaults ran out of memory. The second knob differs: Qdrant's `oversample` rescores oversample times k candidates; SereneDB's `width` rescores a candidate while its code score plus width times the code's estimated error could still beat the k-th exact score. Each group's ladder comes from a calibration pass on the same build that brackets recall 0.90, 0.95 and 0.99.
- **Elasticsearch:** `elasticsearch-hnsw` (Elasticsearch 9.5.6, Lucene HNSW) uses 1-bit `bbq_hnsw` codes, the only Elasticsearch HNSW whose codes fit in RAM at this size: 8-bit would take 253 GB and 4-bit 126 GB, and its 2-bit codes exist only in `bbq_disk`, an IVF index. m=16, ef_construction=256, one shard force-merged to 8 segments, a 31g heap, and the graph, codes and filter structures preloaded at startup (`store.preload`); the float vectors stay on disk. Its knobs are `num_candidates`, the beam in every segment (Elasticsearch caps it at 10,000), and `oversample`, which rereads the shard's best `ceil(k x oversample)` candidates from disk. Measured two weeks after the other two (2026-11-17), on the same machine type with the same flags. Its exact eq-1 row (V37, a `script_score` over the filter) finished no query within an hour and is recorded as an error.
- **Machine:** AWS c7i.24xlarge (96 vCPU, 185 GB RAM), data on EBS (about 560 MB/s, 10K IOPS). Engines are measured one at a time, without warmup.
- **Measurement:** every query is timed once per group. The 10,000 queries are shuffled once with a fixed seed and each point of a group runs its own slice of them, all of it, with no deadline: 1,000 queries at k=10, 500 at k=100 and 200 at k=1000, fewer when the group has so many points that 9,999 queries would not go round (`--point-queries`). Before every group the engine's page cache is emptied: `drop_caches`, plus the vector files the engine memory-maps paged out of its own mappings (`--evict`, `evict_mapped` in settings.yml); graphs and codes stay in RAM. The first query of a group runs untimed and is recorded as `first_query_s`. 32 clients; a cell is the participant's Pareto frontier at the row's recall. Startup ends after the first vector query, which loads every segment's graph.

## Current run: wiki-v3-1024-10m

- **Data:** the first 10,000,000 rows of the same stream, with the same 10,000 queries and filter cases; vectors, graphs and codes all fit in RAM.
- **Participants:** the same three, built the same way (m=16, ef_construction=256, 8 segments; Qdrant ends at 11) but with 8-bit codes and no reranking: SereneDB `usq8` at `sdb_ann_rescore_width = 0`, Qdrant scalar int8 with `rescore` false, Elasticsearch `int8_hnsw` with `oversample` 0. Queries never touch the float vectors. SereneDB and Elasticsearch also run V04, exact search without a filter. SereneDB's pass was rerun on 2026-11-25 with the same 26.11.1 image and procedure and a denser ladder, 19 to 30 points per group instead of 5 to 16, with k=100 and 1000 starting below a beam of k (the engine floors the beam at each segment's share of k).
- **Measurement:** the engine's files are read into the page cache before its pass and nothing is evicted; every point times all 10,000 queries (repeats between points cost nothing when everything is in RAM), every query runs. Without reranking 8-bit codes cap recall near 0.98, so the 0.99 rows are not reached by either engine.

## Layout

```
datasets/<family>.yml     dataset families: source, sizes, filter cases, query rows
lib/vectorbench/          the driver: prepare, run, trace, check, assemble
lib/benchmark.sh          thin entry used by every participant's ./benchmark.sh
lib/s3/                   s3 storage: the box's MinIO, the driver's S3 client, request accounting
<participant>/            one directory per database + index family: scripts, queries, settings, client
frontend/                 the results page (React, single-file build), shared with SereneDB Playground
```

Participants: `serenedb-hnsw-quant`, `serenedb-ivf-quant`, `qdrant-hnsw-quant`, `elasticsearch-hnsw` and `lancedb-ivf-quant`.

## Run

```bash
uv venv .venv && uv pip install --python .venv/bin/python -e .        # or: pip install -e .
export VECTORBENCH_DATA_DIR=/data/vectorbench                        # prepared corpora live here
export PYTHONPATH=lib

# 1. prepare a dataset size: download, attributes, ground truth per filter case
.venv/bin/python -m vectorbench.cli prepare --dataset wiki-v3-1024-10m

# 2. run one participant: install, load, then every group in both views
cd serenedb-hnsw-quant && VECTORBENCH_DATASET=wiki-v3-1024-10m ./benchmark.sh --index
#    or, from anywhere:
.venv/bin/python -m vectorbench.cli run --participant serenedb-hnsw-quant --dataset wiki-v3-1024-10m --index

# 3. assemble every participant's results and build the page
.venv/bin/python -m vectorbench.cli assemble    # --dataset wiki-v3-1024-247m: that dataset only
(cd frontend && npm ci && npm run build)      # -> frontend/index.html, open it in a browser
```

Useful flags for `run`: `--groups none/10,eq-1/*` to run a subset (those groups replace their
predecessors in the participant's existing result file, the rest stay), `--views latency` for one view,
`--query-limit 1000 --passes 1 --deadline 8 --budget 8` for development budgets, `--dry-run` to
print the expanded plan, `--label` to keep two builds of one participant side by side,
`--index-set key=value` to override a key of the participant's index settings (for example
`--index-set storage=view --index-set relation=items_vec` on SereneDB). `scripts/dev-run.sh` runs
everything with development budgets.

`vectorbench check --dataset <family>-100k` verifies a participant on a development slice: every
returned id satisfies the predicate, exactly k ids come back, exact rows reach recall 1.000, and the
plan rules hold.

## S3 storage

```bash
VECTORBENCH_STORAGE=s3 ./benchmark.sh --index        # from serenedb-hnsw-quant/, serenedb-ivf-quant/ or lancedb-ivf-quant/
#    or: vectorbench run --participant serenedb-ivf-quant --dataset wiki-v3-1024-10m --storage s3 --index
```

runs a participant with its data in an S3 bucket, as its own column `<name> (s3)`, for participants
whose `settings.yml` lists `storage: [local, s3]` (SereneDB HNSW and IVF from 26.12.1, LanceDB). The driver
hands the participant the store and a prefix of its own in `VECTORBENCH_S3_*`, wipes the prefix before
an `--index` run, and lets the engine keep at most `--s3-cache-gib` (default 64) of its data in a local
cache. Without `VECTORBENCH_S3_ENDPOINT` the store is the box's MinIO, which `lib/s3/minio` installs
(Pigsty's maintained fork, checksum-verified), starts on `127.0.0.1:9320` and keeps running with its
data and keys in `.minio/`, so a query-only run finds what the `--index` run loaded.

Every group of an s3 run begins with a restart and the engine's local copies of object-store data
deleted (`./drop-local-copies`), so each group starts cold. Every request the engine makes to the
store is counted from the store's own request log, by type (GET, PUT, POST, DELETE, LIST, HEAD, other)
with the bytes sent and read: for the load (`s3_load`), and per group for the engine's start, the
first query, each point and the rest of the group. The bucket's bytes and objects after the load are
`object_bytes` and `object_count`; `disk_bytes` is what stays local. Formats in
[docs/contracts.md](docs/contracts.md) section 18.

## Adding a participant

Copy `qdrant-hnsw-quant/` or `serenedb-hnsw-quant/`, then adjust: `settings.yml` (identity, image, ports, index
parameters and knob ladders per dataset size, plan rules, the storages it supports), `queries.sql` or `queries.json` (one block
per group, the engine's own dialect), `client.py` (connect, prepare a group, search), the lifecycle
scripts (`install start stop check load data-size version`), and the README with the "Facts that are
not in the code" section. The contract is in [docs/contracts.md](docs/contracts.md).

## Methodology

See [docs/methodology.md](docs/methodology.md). In short: participants tune in the open (one index per
dataset size, knobs in the query text, a declared ladder measured point by point); a cell is the
crossing of the participant's own Pareto frontier with the row's recall; two views, 32 clients for
throughput and one client for latency; load is one timer around the participant's whole recipe, and
startup ends when the engine answers a vector query.

## License

Apache-2.0. See NOTICE for the benchmarks and datasets this work draws on.
