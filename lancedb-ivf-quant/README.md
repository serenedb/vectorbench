# LanceDB IVF

Participant `lancedb-ivf-quant`: [LanceDB](https://github.com/lancedb/lancedb) OSS 0.42.1 with an
`IVF_SQ` index, local or on an object store (`storage: [local, s3]`, docs/contracts.md section 18).

| | |
|---|---|
| Image | `vectorbench/lancedb:0.42.1`, built by `install` from `./Dockerfile` (`python:3.12-slim` with `lancedb==0.42.1`, `pyarrow` and `numpy` pinned) when the tag is not present |
| Port | `127.0.0.1:5510`, host networking |
| Container | `vectorbench-lancedb-ivf-quant`, running as the host user |
| Storage | `local` (the engine directory) and `s3` (the bucket prefix the driver hands over) |

## The engine is one process

LanceDB OSS is a library, not a server. Opened in every client process it would keep one cache per
client and read the data once per client, where every other participant's server reads it once and
shares it. So the engine here is `server.py`: one Python process in its own container that embeds
LanceDB, opens the table once and answers every client over a socket. It uses LanceDB's async API on
one event loop. A query's work runs on LanceDB's own threads; the loop only frames requests and
responses: a JSON header plus the float32 vector in, int64 ids out. `client.py` is a thin socket
client. At 100k the server adds about 0.25 ms to a query LanceDB answers in about 3.4 ms in-process.
Being a container, the engine gets the same `--cpuset`, `--memory` and memory peaks as the others.
`ctl.py` (standard library only) is the probe of `check`, `version` and the reset after a load.

## Load (`load.py`, run by `./load` inside the container)

1. `create_table("items")` from the base shards, streamed: `id`, `emb` and the filter columns. Files of up
   to 1 Mi rows (Lance's default), written once, never compacted.
2. `create_index("emb", IvfSq(distance_type, target_partition_size=index.partition_size))`: k-means
   partitions of about `partition_size` rows, 8-bit scalar codes. `index.quant: rq` (RaBitQ) or `pq`
   build the other quantizations.
3. A scalar index per filter column: bitmaps on `cat10`, `cat100`, `cat1000`, `cluster` and `lang`, and a
   B-tree on `num`.

Everything is synchronous: when the last `create_index` returns, the index covers every row and nothing
is left to settle. The load runs inside the engine's container, so its memory peak is the engine's.
It then tells the server to forget any table it had opened, so the next query opens the new one.

## Queries (`queries.json`) and knobs

A block is a Lance SQL predicate (`where`, with `$v $lo $hi $s` bound per query by `client.py`) and the
knobs. A filter is a prefilter: the scalar index selects the rows first, then the vector search runs
over them.

| knob | LanceDB | meaning |
|---|---|---|
| `nprobe` | `minimum_nprobes` | the partitions searched, nearest centroid first. Only a minimum: a filtered query that has not found k rows in them goes on to the next partitions (Lance's own rule), so it returns k rows |
| `refine` | `refine_factor` | 0 answers from the codes; r > 0 rereads `k * r` candidates' full vectors from the data files and reranks them |

Exact groups use `bypass_vector_index()`, a brute-force scan of `emb` (`KNNVectorDistance`). The plan
rules require `ANNIvfPartition` in approximate plans and `KNNVectorDistance` only in exact plans, and a
filter answered from a scalar index (`ScalarIndexQuery`).

## S3 storage

With `--storage s3` the table, its data files and every index are written to the bucket prefix
(`s3://<bucket>/<prefix>/items.lance`), and the engine directory stays empty. LanceDB reads from the
store directly and keeps no local copies: its caches (index partitions up to `env.cache_gib`, file
metadata) are the process's memory, so a restart is all a cold group needs and there is no
`drop-local-copies`. What the smoke run on sift-128-100k showed, for the reading of its columns:

- **Startup is light.** Opening the table and the `check` query read 85 objects, 2.8 MB: manifests,
  index metadata, centroids, the probed partitions. SereneDB IVF read 54.5 MB, nearly all of its data.
- **Partitions are cached, data columns are not.** Once a partition is in the index cache it is not read
  again, but every query reads its top-k `id` values from the data file: about one GET (140 KB) per
  query. `refine: 2` adds a read of each candidate's vector, about 20 GETs per query at k=10. An exact
  query reads the whole `emb` column from the store every time: 51 MB at 100k.

## Facts that are not in the code

- **Ladders are generic.** `defaults` covers development slices; a dataset size gets its own ladder
  from a calibration pass before it is published. `nprobe` is not SereneDB's: Lance has one IVF index
  over the whole table, SereneDB one per segment.
- **Startup includes Python.** The container's process imports LanceDB before it listens, about 1.25 s of
  the 1.7 s startup at 100k.
