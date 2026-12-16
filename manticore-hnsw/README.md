# Manticore Search HNSW

Participant `manticore-hnsw`: [Manticore Search](https://github.com/manticoresoftware/manticoresearch) with a
`float_vector` attribute indexed by HNSW (the Manticore Columnar Library's `knn` module, an hnswlib fork), in the
official container image, one real-time table, queried in SQL.

| | |
|---|---|
| Image | `manticoresearch/manticore:32.1.3` (`settings.yml: env.image`; MCL 12f86b4, hnswlib 65c9db8). `install` pulls it only when the tag is not present locally. |
| Ports | `127.0.0.1:9306` MySQL protocol (load, `explain`), `127.0.0.1:9308` HTTP (queries, `check`, `version`), host networking |
| Client | SQL over HTTP (`POST /sql?mode=raw`, one kept-alive connection per client process, answers parsed with orjson). `connection.protocol: mysql` sends the same SQL through pymysql, 3-8% slower at 32 clients at 10M |
| Table | `items`: the attribute columns row-wise, `emb float_vector` columnar with its HNSW index; one graph per disk chunk |
| Container | `vectorbench-manticore-hnsw`, `searchd -c /vectorbench/manticore.conf --nodetach` (the config `start` writes), optional `--cpuset-cpus` and `--memory` (no swap), `nofile` 131072, data bind-mounted at `/var/lib/manticore`, log at `/var/log/manticore` |

## Load recipe (`load` -> `load.py`)

1. `CREATE TABLE items (cat10 int, cat100 int, cat1000 int, num int, `cluster` int, ts timestamp, lang string, title
   string, emb float_vector knn_type='hnsw' knn_dims='1024' hnsw_similarity='ip' hnsw_m='16' hnsw_ef_construction='256'
   quantization='...' engine='columnar' fast_fetch='0') binlog='0' rt_mem_limit='...' optimize_cutoff='8'
   diskchunk_flush_write_timeout='-1' diskchunk_flush_search_timeout='-1'`.
2. The rows are cut into `flushes` equal slices. Per slice: insert it with multi-row `INSERT`s over the MySQL
   protocol (1,000 rows per statement, 32 processes, 10,000-row jobs), then `FLUSH RAMCHUNK items`, which writes the
   slice as one disk chunk and builds its graph on every CPU (`knn_parallel_build`). SQL rather than HTTP `/bulk`:
   searchd takes 0.19 s for 1,000 rows as an `INSERT` and 0.87 s for the same rows as NDJSON.
3. When `flushes` > `segments`: `OPTIMIZE TABLE items OPTION cutoff=8`, polled until 8 disk chunks remain.
4. Settle: no merge running and the chunk count unchanged for six 5-second polls; row count and chunk count checked.

Phases reported: `ddl`, `ingest`, `index` (the flushes), `compaction` (merge and settle). `VB_LOAD_LIMIT_ROWS` loads
only the first N rows.

## Index configuration per size

| size | codes | float vectors | rescoring | load |
|---|---|---|---|---|
| `wiki-v3-1024-10m` | `quantization='8bit'`, in RAM | columnar, in the page cache | none (`rescore=0`) | 8 flushes of 1.25M rows, no merge |
| `wiki-v3-1024-247m` | `quantization='1bit'` (1-bit stored, 4-bit query), in RAM | columnar, 1 TB on disk | `k x oversampling` candidates per query | 32 flushes of ~7.7M rows, merged to 8 |

Only 10M has been measured so far; the 247M row is the planned build, and its ladders wait for a calibration pass.

Both: `m = 16`, `ef_construction = 256`, 8 disk chunks. Manticore 32.1.3 offers `8bit`, `1bit` and `1bitsimple`
codes (4-bit is "no longer supported" in the library). At 10M 8-bit codes without rescoring match the other engines;
at 247M 8-bit codes would take 253 GB, so the codes are 1-bit, as Elasticsearch's `bbq_hnsw` and pgvector's `bit`
graph, against 2-bit for SereneDB and Qdrant.

## Queries (`queries.sql`) and knobs

One statement per group: `SELECT id FROM items WHERE knn(emb, $q, {options}) [AND filter] LIMIT $k OPTION threads=N`.

| knob | option | meaning |
|---|---|---|
| `ef` | `ef` | the beam of the graph walk in every disk chunk; the walk uses `max(ef, k)` without rescoring and `max(ef, k x oversampling)` with it, so a smaller ef changes nothing |
| `rescore` | `rescore` | `0` answers from the codes; `1` rereads the table's best `k x oversampling` candidates (counted once per table, not per chunk) at full precision |
| `os` | `oversampling` | candidates per chunk = `k x oversampling`, read only when `rescore = 1`; a float literal (`3.0`, not `3`) |
| `et` | `early_termination` | Manticore's adaptive stop of the walk (its default, on); the library turns it off when a chunk is asked for 10 or fewer rows. The k = 100 and 1000 ladders measure both: at k = 100 off is faster at recall 0.95 and reaches higher recall, at k = 1000 on is faster below ~0.97 |
| `thr` | `OPTION threads` | threads one query may use, 2 to 8. 8 is one per disk chunk, Manticore's default for a vector query; 1 to 8 return the same rows and differ only in speed. At 32 clients 2 is fastest when a chunk search is cheap (low ef, k = 10), 4 or 8 when it is expensive |

Filtered groups put the predicate next to `knn()`. Manticore applies it inside the walk (`prefilter`, its default):
ACORN-1 exploration when fewer than 60% of rows pass, and per chunk it scores the matching rows directly, skipping the
graph, when `ln(chunk rows) x max(ef, requested)` reaches the number of matching rows (its estimate from the secondary
indexes) or the request exceeds them. Exact groups set `fullscan=1, rescore=0`: no graph, `knn_dist()` computed from
the stored float vectors for every row the filter admits.

`client.explain` runs the query with `SET profiling=1` and reads `DEBUG META`: `walk=hnsw` when any chunk's graph
computed distances, `walk=scan` otherwise. `plan_rules` require `fullscan=1` and `walk=scan` in exact plans, no
`walk=hnsw` there, and no `fullscan=1` in approximate ones.

## Facts that are not in the code

- **`OPTION threads` never exceeds the chunk count.** By default Manticore gives a vector query one thread per chunk. An
  explicit value above the chunk count lifts that cap and splits each chunk into row ranges, and the answers change: at
  10M, k = 10, ef 10, recall is 0.69 at 1 to 8 threads and 0.45 at 16.
- **Filtered recall jumps where a chunk switches to scoring its matching rows.** With 1.25M rows per chunk the switch is at
  ef = matching rows / 14.04: ~890 for the 1% filters, 83-95 for 0.1%, 713 for a language, ~8,930 for the 10% filters. The
  10M ladders are dense around those values so that every bar's bracket stays within the density rule.
- **Document ids are the dataset id + 1.** Manticore reserves id 0; `client.py` subtracts one.
- **`cluster` is a reserved word** in Manticore SQL (replication clusters), so the DDL and the `corr`/`xcorr` queries quote it in backticks.
- **The vector is columnar.** Row-wise it would sit in the blob file next to `lang` and `title`: every `lang` check in
  the walk would touch a page of vectors, and searchd's default `mmap_preread` of blob files would read all of them
  at startup (1 TB at 247M). `fast_fetch='0'` keeps it out of the docstore, which would store it twice.
- **Chunks are graphs, and a merge rebuilds the merged graph.** So the load writes chunks of the final size where it
  can. Left alone Manticore would merge a KNN table down to physical cores / 2 chunks (24 on c7i.24xlarge); the
  config turns `auto_optimize` off and the table keeps `optimize_cutoff = 8`.
- **Server settings** (`common.sh: write_conf`): `knn_parallel_build` = CPU count (the default caps a graph build at
  4 workers), `auto_optimize = 0`, Buddy off (`buddy_path =`, the PHP sidecar for commands searchd lacks; nothing here
  uses it), `client_timeout = 24h` (client connections idle between groups), `net_workers` 1 (its default,
  `VB_NET_WORKERS` to change). The binlog is off for the table, as pgvector loads without WAL; flushed chunks are
  durable.
- **No binary vector parameter.** Prepared statements' `?VEC?` placeholder pastes text into the query, so the vector
  travels as SQL text on either transport (about 11 KB at 1024 dimensions); orjson writes float32 values exactly.
- **`max_matches` is left alone.** Manticore sizes the result queue for `k x oversampling` itself; an explicit value
  would cap the rescore.
- **Startup includes the first vector query.** searchd reads every chunk's graph into its heap when it opens the
  table; `start` launches a background query that waits for the server and runs one KNN search, and `check` succeeds
  only after it.
- **Eviction.** The columnar vector files (`.spc`) are memory-mapped; `evict_mapped: [.spc]` pages them out of
  searchd's mappings. Graphs and codes are in the heap; the row-wise attributes and secondary indexes stay mapped.
- **Disk at 247M.** About 1.1 TB after the load (1 TB of float vectors, ~70 GB of graphs), plus one merged chunk in
  flight during `OPTIMIZE`.
