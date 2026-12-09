"""LanceDB load recipe, run by ./load inside the engine container: write the Lance dataset from the
base shards, build the IVF index on `emb` and a scalar index on every filter column, then report.

Everything LanceDB OSS does here is synchronous: when create_index returns, the index covers every
row and nothing is left to settle. The dataset is written once, in files of up to 1 Mi rows (Lance's
default), and never compacted.

Index settings (settings.yml `index`, as VB_INDEX_*):
  quant           sq (IVF_SQ, 8-bit scalar codes), rq (IVF_RQ, RaBitQ) or pq (IVF_PQ)
  partition_size  target rows per IVF partition (Lance's target_partition_size); `partitions` instead
                  fixes the count
  bits            code bits for rq and pq
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import lancedb
import pyarrow as pa
import pyarrow.parquet as pq
from lancedb.index import BTree, Bitmap, IvfPq, IvfRq, IvfSq

from lanceconf import COLUMN, TABLE, location, metric

COLUMNS = ["id", COLUMN, "cat10", "cat100", "cat1000", "num", "cluster", "lang"]
# Low-cardinality equality filters get bitmaps, the range filter a B-tree.
SCALAR = {"cat10": Bitmap, "cat100": Bitmap, "cat1000": Bitmap, "cluster": Bitmap, "lang": Bitmap, "num": BTree}


def setting(name: str, default: str = "") -> str:
    return os.environ.get(f"VB_INDEX_{name.upper()}", default).strip()


def vector_index() -> object:
    quant = setting("quant", "sq").lower()
    kw: dict[str, object] = {"distance_type": metric()}
    if setting("partitions"):
        kw["num_partitions"] = int(setting("partitions"))
    elif setting("partition_size"):
        kw["target_partition_size"] = int(setting("partition_size"))
    if quant == "sq":
        return IvfSq(**kw)
    if quant == "rq":
        return IvfRq(**kw, **({"num_bits": int(setting("bits"))} if setting("bits") else {}))
    if quant == "pq":
        return IvfPq(**kw, **({"num_bits": int(setting("bits"))} if setting("bits") else {}))
    raise SystemExit(f"index.quant must be sq, rq or pq, got {quant!r}")


def main() -> int:
    dataset = Path(os.environ.get("VECTORBENCH_DATASET_DIR", "/dataset"))
    shards = sorted((dataset / "base").glob("part_*.parquet"))
    if not shards:
        raise SystemExit(f"no base/part_*.parquet under {dataset}")
    present = set(pq.read_schema(shards[0]).names)
    columns = [c for c in COLUMNS if c in present]
    schema = pa.schema([pq.read_schema(shards[0]).field(c) for c in columns])

    def batches():
        for shard in shards:
            yield from pq.ParquetFile(shard).iter_batches(columns=columns, batch_size=65536)

    uri, options = location()
    db = lancedb.connect(uri, storage_options=options or None)
    print(f"loading {len(shards)} shards into {uri}", flush=True)

    phases: dict[str, float] = {}
    t0 = time.monotonic()
    table = db.create_table(TABLE, data=pa.RecordBatchReader.from_batches(schema, batches()), mode="overwrite")
    phases["ingest"] = round(time.monotonic() - t0, 3)

    t0 = time.monotonic()
    table.create_index(COLUMN, config=vector_index(), name=f"{COLUMN}_idx")
    phases["index"] = round(time.monotonic() - t0, 3)

    t0 = time.monotonic()
    for col, kind in SCALAR.items():
        if col in columns:
            table.create_index(col, config=kind(), name=f"{col}_idx")
    phases["scalar_index"] = round(time.monotonic() - t0, 3)

    rows = table.count_rows()
    vstats = table.index_stats(f"{COLUMN}_idx")
    if vstats is None or getattr(vstats, "num_unindexed_rows", 0):
        raise SystemExit(f"vector index incomplete: {vstats}")
    indices = {}
    for ix in table.list_indices():
        indices[ix.name] = {"type": ix.index_type, "bytes": getattr(ix, "size_bytes", None)}
    stats = table.stats()  # a dict: total_bytes, num_rows, fragment_stats, ...
    info = {"rows": rows, "metric": metric(), "quant": setting("quant", "sq"), "index_type": vstats.index_type,
            "indices": indices, "fragments": (stats.get("fragment_stats") or {}).get("num_fragments"),
            "table_bytes": stats.get("total_bytes"), "location": "s3" if uri.startswith("s3://") else "local"}
    print(f"{rows} rows, indexes {sorted(indices)}", flush=True)
    print("VECTORBENCH_PHASES=" + json.dumps(phases))
    print("VECTORBENCH_INFO=" + json.dumps(info, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
