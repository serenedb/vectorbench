"""s3 storage is a column of its own (docs/contracts.md section 18): its own result file, its own load
record that a query-only run never takes from the local build, and its own entry in the assembled
page next to the local one."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from vectorbench.assemble import collect_results
from vectorbench.engine import SCRIPTS, Participant
from vectorbench.results import ResultFile
from vectorbench.runner import Runner


def participant(tmp_path: Path, storage: list[str] | None = None) -> Participant:
    d = tmp_path / "eng-hnsw"
    d.mkdir()
    settings = "participant: {name: Eng HNSW}\n" + (f"storage: {storage}\n" if storage else "")
    (d / "settings.yml").write_text(settings)
    for s in SCRIPTS:
        (d / s).write_text("#!/bin/sh\n")
        os.chmod(d / s, 0o755)
    return Participant(d)


def test_paths(tmp_path: Path) -> None:
    p = participant(tmp_path, ["local", "s3"])
    assert p.storages == ["local", "s3"]
    assert p.result_path("sift-128-100k").name == "eng-hnsw_sift-128-100k.json"
    assert p.result_path("sift-128-100k", storage="s3").name == "eng-hnsw_s3_sift-128-100k.json"
    assert p.result_path("sift-128-100k", "b2", "s3").name == "eng-hnsw_b2_s3_sift-128-100k.json"
    assert p.load_record_path("sift-128-100k").name == "sift-128-100k.json"
    assert p.load_record_path("sift-128-100k", "s3").name == "sift-128-100k.s3.json"


def test_local_only_by_default(tmp_path: Path) -> None:
    assert participant(tmp_path).storages == ["local"]


def test_engine_dir_per_storage(tmp_path: Path) -> None:
    p = participant(tmp_path, ["local", "s3"])
    fam = SimpleNamespace(dataset_id=lambda size: f"sift-128-{size}", metric="l2", dims=128)
    local = p.env(fam, "100k", tmp_path, None, None)
    s3 = p.env(fam, "100k", tmp_path, None, None, storage="s3", s3_cache_gib=8)
    assert local["VECTORBENCH_ENGINE_DIR"].endswith("engines/eng-hnsw/sift-128-100k")
    assert s3["VECTORBENCH_ENGINE_DIR"].endswith("engines/eng-hnsw/sift-128-100k.s3")
    assert (local["VECTORBENCH_STORAGE"], s3["VECTORBENCH_STORAGE"]) == ("local", "s3")
    assert s3["VECTORBENCH_S3_CACHE_GIB"] == "8"


def test_s3_never_takes_the_local_load_record(tmp_path: Path) -> None:
    p = participant(tmp_path, ["local", "s3"])
    p.load_record_path("sift-128-100k").write_text(json.dumps({"load_time": 1.0, "disk_bytes": 100}))
    rf = ResultFile(p.result_path("sift-128-100k", storage="s3"), {"dataset": "sift-128-100k"})
    runner = SimpleNamespace(p=p, dataset="sift-128-100k", opts=SimpleNamespace(storage="s3"))
    with pytest.raises(SystemExit, match="no s3 load record"):
        Runner.apply_load_record(runner, rf)  # type: ignore[arg-type]
    p.load_record_path("sift-128-100k", "s3").write_text(json.dumps(
        {"load_time": 2.0, "disk_bytes": 10, "object_bytes": 90, "object_count": 3, "s3_load": {"bytes_in": 90}}))
    Runner.apply_load_record(runner, rf)  # type: ignore[arg-type]
    assert (rf.obj["load_time"], rf.obj["disk_bytes"], rf.obj["object_bytes"], rf.obj["object_count"]) == (2.0, 10, 90, 3)
    assert rf.obj["s3_load"] == {"bytes_in": 90}


def test_assemble_keeps_both_storages(tmp_path: Path) -> None:
    res = tmp_path / "eng-hnsw" / "results"
    res.mkdir(parents=True)
    for name, storage in (("eng-hnsw_sift-128-100k.json", None), ("eng-hnsw_s3_sift-128-100k.json", "s3")):
        doc = {"participant": "eng-hnsw", "dataset": "sift-128-100k", "groups": []}
        if storage:
            doc["storage"] = storage
        (res / name).write_text(json.dumps(doc))
    kept = collect_results(tmp_path)
    assert sorted(r.get("storage") or "local" for r in kept) == ["local", "s3"]
