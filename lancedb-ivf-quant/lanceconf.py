"""Where the Lance dataset lives and how it is searched, shared by server.py and load.py (both run in
the engine container)."""

from __future__ import annotations

import os

TABLE = "items"
COLUMN = "emb"
# VectorBench's family metric to Lance's distance type; ip on unit vectors (wiki-v3) is dot.
METRICS = {"l2": "l2", "ip": "dot", "dot": "dot", "cosine": "cosine"}


def metric() -> str:
    return METRICS[os.environ.get("VECTORBENCH_METRIC", "l2")]


def location() -> tuple[str, dict[str, str]]:
    """The database URI and the object-store options: the engine directory, or with s3 storage the
    bucket prefix the driver handed over (docs/contracts.md section 18)."""
    e = os.environ
    if e.get("VECTORBENCH_STORAGE", "local") != "s3":
        return e.get("VECTORBENCH_ENGINE_DIR", "/engine"), {}
    endpoint = e["VECTORBENCH_S3_ENDPOINT"]
    options = {
        "endpoint": endpoint,
        "region": e.get("VECTORBENCH_S3_REGION", "us-east-1"),
        "aws_access_key_id": e["VECTORBENCH_S3_ACCESS_KEY_ID"],
        "aws_secret_access_key": e["VECTORBENCH_S3_SECRET_ACCESS_KEY"],
        "allow_http": "true" if endpoint.startswith("http://") else "false",
        "virtual_hosted_style_request": "true" if e.get("VECTORBENCH_S3_URL_STYLE", "path") == "vhost" else "false",
    }
    return f"s3://{e['VECTORBENCH_S3_BUCKET']}/{e['VECTORBENCH_S3_PREFIX'].strip('/')}", options
