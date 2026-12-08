# SereneDB IVF

Participant `serenedb-ivf-quant`: [SereneDB](https://github.com/serenedb/serenedb) with an `ivf`
vector index inside its inverted index, queried in SQL over the Postgres wire protocol. It is
`serenedb-hnsw-quant` with another index: every script, the client and the load recipe are that
participant's (symlinks); `settings.yml`, `queries.sql` and this file are its own.

| | |
|---|---|
| Image | `serenedb/serenedb:26.12.1` (`settings.yml: env.image`); `VB_BINARY` runs a native `serened` instead |
| Port | `127.0.0.1:5501`, host networking |
| Container | `vectorbench-serenedb-ivf-quant` |
| Storage | `local` and `s3` (`--storage s3`, docs/contracts.md section 18) |

## Index

`CREATE INDEX items_vec ON items USING inverted(id, cat10, cat100, cat1000, num, cluster, lang,
emb ivf (metric = ..., quant = 'usq8', compression = false))`, 8 segments. Each segment's vectors are
clustered at `CREATE INDEX` time into clusters of `sdb_ivf_posting_size` vectors (`index.posting_size`,
1024), so the cluster count of a segment follows its rows.

## Queries (`queries.sql`) and knobs

One block per group, the same SQL as `serenedb-hnsw-quant` with the IVF knob.

| knob | setting | meaning |
|---|---|---|
| `nprobe` | `sdb_ivf_search_nprobe` | the clusters searched in every segment, nearest to the query first |
| `width` | `sdb_ann_rescore_width` | a candidate from any segment is reread at full precision while its code score plus `width` times the code's estimated error could still beat the k-th full-precision score found so far; 0 answers from the codes |

Exact groups set `sdb_ann_force_exact = on`, as in `serenedb-hnsw-quant`. The plan rules are that
participant's: EXPLAIN of an IVF search shows `IRESEARCH_SCAN` with `Score:`.

## Facts that are not in the code

- **Why IVF on s3.** An IVF search reads the codes of the clusters it probes, through the server's
  block cache, and nothing else; HNSW reads every segment's graph and codes into memory when it first
  uses the segment. On an object store a restarted IVF engine fetches what its queries probe, where
  HNSW fetches the whole index at startup (`s3.start`).
- **Ladders are generic.** `defaults` covers development slices; a dataset size gets its own ladder
  from a calibration pass before it is published.
