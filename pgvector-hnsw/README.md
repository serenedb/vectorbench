# pgvector HNSW

Participant `pgvector-hnsw`: the pgvector extension's HNSW index in PostgreSQL, in the official
`pgvector/pgvector` container image, single server, one table, one graph.

| | |
|---|---|
| Image | `pgvector/pgvector:0.8.7-pg18-trixie` (pgvector 0.8.7 on PostgreSQL 18.7; `settings.yml: env.image`). `install` pulls it only when the tag is not present locally. |
| Port | `127.0.0.1:5501`, host networking |
| Client | psycopg 3, binary protocol, one connection per client process; the query vector is sent in pgvector's binary `vector` form |
| Table | `items`: the attribute columns, the float32 vector `emb vector(1024)` (out of line, in TOAST) and the column the graph indexes, a stored generated column kept inline (`STORAGE PLAIN`) |
| Container | `vectorbench-pgvector-hnsw`, `--shm-size` for parallel index builds, optional `--cpuset-cpus` and `--memory` (no swap), the data directory bind-mounted at `/var/lib/postgresql` |

## Load recipe (`load` -> `load.py`)

1. One transaction: `CREATE TABLE`, then `COPY ... (FORMAT BINARY, FREEZE)` of every dataset file,
   encoded by a pool of converter processes and streamed through one connection. With
   `wal_level = minimal` a table created in the same transaction writes no WAL (it is fsynced at
   commit), and `FREEZE` writes the rows frozen and all-visible, so no `VACUUM` is owed.
2. `ANALYZE`.
3. The HNSW index (`m = 16`, `ef_construction = 256`) with 95 parallel workers plus the leader and
   `maintenance_work_mem` large enough for the whole graph, so the build never leaves pgvector's
   in-memory phase.
4. A B-tree on every filtered column (`cat10`, `cat100`, `cat1000`, `num`, `cluster`, `lang`), the
   shape pgvector's README recommends for filtering.
5. `ANALYZE` again, `CHECKPOINT`, row count check.

Phases reported: `ingest`, `analyze`, `index` (HNSW), `btree`, `settle`. `VB_LOAD_LIMIT_ROWS` loads only
the first N rows, for a pilot.

## Index configuration per size

| size | graph | bits per dimension | rerank | layout |
|---|---|---|---|---|
| `wiki-v3-1024-10m` | `emb_h halfvec(1024)`, a stored column generated as `emb::halfvec(1024)` | 16 | none | one table, one graph |
| `wiki-v3-1024-247m` | the expression `binary_quantize(emb)::bit(1024)` | 1 | `k x os` candidates by Hamming distance re-scored with the float32 vectors | 8 range partitions, one graph each |

At 247M the 1-bit graph is the only one whose working set fits in RAM: per row it is ~417 B of graph, ~109 B of
the table's main fork and ~64 B of TOAST index, ~146 GB in all, held in `shared_buffers` (135 GB: the graphs and the main fork whole, ~60% of the TOAST index; the rest of RAM goes to 32 backends and the benchmark client) and read in at
startup. The float32 vectors, ~5.46 KB a row in TOAST (1.35 TB), stay on disk; each re-scored row is about one 8 KB
read. One 247M graph would need ~200 GB to build in memory, so the table is 8 partitions of ~31M rows, which is also
the segment count of the other engines.

The 247M load differs from the 10M one in three ways, all measured on a 30.85M-row pilot (one partition):

- **`shared_buffers` 16 GB while loading.** COPY writes the TOAST pages through `shared_buffers` with no ring
  buffer; with the query-time 140 GB the pilot filled them and left the machine 2 GB of RAM.
- **Autovacuum off while loading, and a VACUUM in the load.** `COPY FREEZE` leaves the main heap all-visible but
  not the TOAST pages, so the first vacuum rewrites every TOAST page: 889 s per partition in the pilot. Left to
  autovacuum it started during the pilot's graph build and ran the machine out of memory; during the queries it
  would compete for the disk. The load runs it beside the graph builds (963 s per partition), on the other end of
  the partition list, and resets autovacuum to its default at the end.
- **Partitions loaded in parallel**, each created and filled in its own transaction (`COPY FREEZE`, no WAL).

pgvector offers HNSW over `vector` (float32), `halfvec` (float16) and `bit` (binary quantization);
there are no 8-bit or 4-bit codes. At 10M the other engines use 8-bit codes without reranking; the
nearest pgvector has is `halfvec`, so its codes are twice as wide as theirs and its recall is not capped
by quantization. At 247M pgvector's 1-bit codes are as narrow as Elasticsearch's `bbq_hnsw` and narrower
than the 2-bit codes of SereneDB and Qdrant; they are plain sign bits compared by Hamming distance, so the
rerank needs many candidates (at 10M, ~1,000 for recall 0.96 at k = 10).

## Queries (`queries.sql`) and knobs

One knob, `ef`, chooses the plan and its beam, so a plan the beam does not affect is measured once:

| `ef` | plan | what runs |
|---|---|---|
| a number | HNSW | `hnsw.ef_search = ef` (pgvector caps it at 1000) and `enable_sort = off`, so the order must come from the HNSW index |
| `btree` | B-tree | `enable_indexscan = off`, so the HNSW index is not used: the B-tree on the filtered column finds the matching rows and Postgres sorts them by the same halfvec distance |

Every HNSW point runs `hnsw.iterative_scan = relaxed_order`: when the filter rejects rows, or k is above
`ef_search`, the scan resumes the walk instead of returning short. `hnsw.max_scan_tuples = 2000000` and
`hnsw.scan_mem_multiplier = 20` keep that resumed walk from being cut short at 10M; with the defaults
(20,000 tuples, 1 x `work_mem`) every 1% k = 1000 query came back short. At 247M the multiplier is 1: each
query runs one scan per partition, and at 4 the 32 clients x 8 scans x 256 MB ran the machine out of memory.
pgvector applies a filter to the rows the walk returns; it does not filter inside the walk.

Which groups offer which plan (10M):

| groups | plans | why |
|---|---|---|
| unfiltered, 10% filters, `lang`, `xlang` | HNSW | the walk meets matches quickly; the B-tree plan would sort 10% of the table |
| 1% filters (`eq-1`, `range-1`, `and-1`, `corr`) at k = 10 and 100 | HNSW and B-tree | HNSW reaches recall 0.93-0.95 at k = 10 in 25-45 ms; the B-tree plan scores all ~100K matching rows for recall 1.0 |
| 1% filters at k = 1000 | B-tree (`corr`: both) | the HNSW walk takes ~1.5 s per query for recall 0.98 |
| `eq-0.1` | B-tree | ~20 ms per query exact, against ~160 ms for recall 0.97 on the HNSW walk |
| `xcorr` | B-tree | the HNSW walk never reaches the farthest cluster: recall 0.01 after 2M visited tuples, 9 s per query |

Left alone, the planner picks per query, and its pick changes with `ef_search` and the argument: at 10M
it takes the B-tree for `eq-0.1` and `xcorr` at k >= 100 and for some `corr` clusters. A ladder point
would then mix plans, so each point forces one, and the curve is the frontier over both.

Exact groups order by the float32 column, `emb <#> $q`, which no index answers. The unfiltered one is a
parallel sequential scan; the filtered one reads the matching rows through the B-tree on `cat100`.
`plan_rules` require the HNSW index or a B-tree bitmap scan in every approximate plan, no sequential scan
there, and no HNSW index in an exact one.

## Results

Throughput at 32 clients, QPS at the row's recall bar, read off each group's frontier; "max x" means the curve
stops at recall x below the bar.

| | 10M | 247M |
|---|---|---|
| load | 1,520 s (ingest 336, HNSW 1,055) | 17,562 s (ingest 6,132, 8 graphs 9,061, vacuum tail 1,931) |
| disk | 110 GB | 1.51 TB (graphs 99.8 GiB, main fork 25.8 GiB, TOAST index 15.5 GiB) |
| startup (prewarm + first query) | 20 s | 491 s |
| none/10 at 0.90 / 0.95 / 0.99 | 7,344 / 4,460 / 1,362 | 88 / 30 / max 0.980 |
| none/100, none/1000 at 0.95 | 2,171, 658 | 2.3, 0.3 |
| eq-10/10, eq-10/100, eq-10/1000 at 0.95 | 2,317, 660, 106 | 24, 2.5, 0.3 |
| eq-1/10 at 0.95 / 0.99 | HNSW max 0.95, B-tree 1.0 (gap) | 18 / 8 |
| eq-1/100, eq-1/1000 at 0.95 | 106, 92 | 3.7, max 0.948 |
| eq-0.1/10, eq-0.1/100, eq-0.1/1000 at 0.95 | 1,108 (B-tree), 1,098, - | 7.8, 2.2, max 0.68 |
| corr/10 at 0.95 | 3,611 | 38 |
| xcorr/10, xcorr/100, xcorr/1000 at 0.95 | 1,489 (B-tree), 1,372, n/a | 6.1 (B-tree), 50, 102 |
| lang/10, xlang/10 at 0.95 | 1,572, max 0.929 | 17, 5 |
| exact/eq-1/10 | 14 | 0.003 (a query reads ~2.5M float32 vectors, ~23 min under load) |

At 247M every re-scored candidate is a random TOAST read from disk, so QPS falls roughly with k x os; the graph
walk itself is cheap. The 1% filters at k = 1000 (`eq-1`, `range-1`, `and-1`) stop at recall 0.947-0.948: the
partition scans use their whole 1 x `work_mem` (the 32 backends' private memory reached ~15 GiB, 32 x 8 x 64 MB),
so a larger `os` adds almost nothing, and 2 x would not fit beside the 135 GB of `shared_buffers`. `xcorr` takes
the B-tree plan, as at 10M: the filter applies after the walk, which never reaches the farthest cluster (recall
0.0002 at `ef_search` 1000, `os` 20). The plan reads every row of the cluster and sorts by the float32 distance.
The 10,000 queries name only 7 far clusters, 16K to 2.5M rows; the measured slices hit 5 of them, ~400K rows in
all, so after the first queries those rows are in `shared_buffers`: xcorr/10, the first group, runs at 6.1 QPS
(p50 1.1 s), xcorr/100 and xcorr/1000 after it at 50 and 102.

## Facts that are not in the code

- **Why the indexed column is stored, not an expression.** Postgres evaluates the `ORDER BY`
  expression again for every row an index scan returns, even though the index already ordered them.
  With an expression index on `emb::halfvec(1024)` that means de-TOASTing the 4 KB float32 vector of
  every result: a k = 1000 query read 1,321 TOAST blocks and 3,004 TOAST index blocks. A stored
  `halfvec` column kept inline makes that re-evaluation a read of the row the scan fetches anyway,
  which is what pgvector's README advises ("use `halfvec`", "use `PLAIN` storage").
- **TOAST overhead.** A float32 `vector(1024)` is 4,104 bytes, above Postgres' 2 KB TOAST threshold, so
  it is stored out of line in three chunks; chunk sizes do not tile the 8 KB page, and the TOAST table
  takes about 5.5 KB per vector.
- **One graph.** A Postgres index is one structure; there are no segments to merge or match. The other
  engines search 8 segments (Qdrant ends at 9 to 11).
- **Plans.** `plan_cache_mode = force_custom_plan` plans every execution with its real arguments, so the
  plan that runs is the plan the driver's `EXPLAIN` checked. Every block starts with `RESET ALL`: a client
  connection runs every point of a group in turn and `SET` persists, so without it a point inherits the
  plan setting of the point before.
- **Recall ceilings.** `ef_search` stops at 1000, so unfiltered k = 1000 tops out near recall 0.95 and k =
  100 near 0.99; re-sorting a larger slice of the relaxed-order scan (pgvector's recipe for `relaxed_order`)
  changed no recall at 10M, because the scan already returns rows nearly in distance order. On 1% filters at
  k = 10 the HNSW plan tops out at ~0.95 and the B-tree plan is at 1.0, with nothing in between.
- **247M group order.** `--evict` empties the page cache before every group but cannot touch `shared_buffers`,
  where the graphs live. `exact/eq-1/10` reads its ~10M float32 vectors through `shared_buffers` (TOAST reads use
  no ring buffer) and left 4 of the 99.8 GiB of graphs there, so the group after it started against graphs read
  back from disk (`lang/10`: first query 979 s, first point 0.9 QPS, against 7 s and 16 QPS warm). `lang/10` and
  `xlang/10`, the only groups after it, were re-run after a fresh start (`vectorbench-runs/pgv/fix247m.sh`),
  together with `eq-0.1/10` and `and-1/10`, whose ladders had bracketed 0.95 0.025 apart.
- **Startup.** `start` reads the table's main fork and every index into `shared_buffers` with
  `pg_prewarm`, then answers one HNSW query; `check` succeeds only after that, so the warm-up is part of
  the measured startup, as SereneDB's first query and Elasticsearch's `store.preload` are.
