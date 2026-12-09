"""lib/s3/account.py: the store's requests land in the run's windows (load, and per group its start,
first query, points and the rest of its span), the driver's own requests and other buckets are left
out, errors are counted."""

import datetime
import json
import subprocess
import sys
from pathlib import Path

ACCOUNT = Path(__file__).resolve().parent.parent / "lib" / "s3" / "account.py"
T0 = datetime.datetime(2026, 12, 2, 12, 0, 0, tzinfo=datetime.timezone.utc).timestamp()
CLASSES = ("get", "put", "post", "delete", "list", "head", "other")


def stamp(t: float) -> str:
    whole = datetime.datetime.fromtimestamp(int(t), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{whole}.{round((t - int(t)) * 1e9):09d}Z"


def entry(t, name, bucket="bench", agent="engine", trigger="incoming", rx=0, tx=0, status=200):
    return {"time": stamp(T0 + t), "trigger": trigger, "userAgent": agent,
            "api": {"name": name, "bucket": bucket, "rx": rx, "tx": tx, "statusCode": status}}


def run_account(tmp_path: Path, events, entries) -> dict:
    timeline = tmp_path / "timeline.jsonl"
    with timeline.open("w") as f:
        for t, ev, *extra in events:
            f.write(json.dumps({"t": T0 + t, "ev": ev, **(extra[0] if extra else {})}) + "\n")
    with (tmp_path / "audit-20261202.jsonl").open("w") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")
    out = subprocess.run([sys.executable, str(ACCOUNT), str(timeline), str(tmp_path), "bench"],
                         check=True, capture_output=True, text=True).stdout
    return json.loads(out)


def test_windows(tmp_path: Path) -> None:
    a, b = "throughput:none/10", "throughput:eq-1/10"
    events = [(0, "run_start"), (1, "load_start"), (10, "load_end"),
              (21, "cycle_start", {"g": a}), (22, "stopped", {"g": a}), (23, "ready", {"g": a}),
              (23.5, "first_start", {"g": a}), (23.8, "first_end", {"g": a}),
              (24, "point_start", {"g": a, "i": 0}), (26, "point_end", {"g": a, "i": 0}),
              (27, "point_start", {"g": a, "i": 1}), (28, "point_end", {"g": a, "i": 1}),
              (30, "cycle_start", {"g": b}), (31, "stopped", {"g": b}), (32, "ready", {"g": b}),
              (33, "point_start", {"g": b, "i": 0, "p": 0}), (33.4, "point_end", {"g": b, "i": 0, "p": 0}),
              (33.6, "point_start", {"g": b, "i": 0, "p": 1}), (34, "point_end", {"g": b, "i": 0, "p": 1}),
              (35, "final_stop_start"), (36, "final_stopped"), (37, "run_end")]
    entries = [
        entry(0.5, "ListObjectsV2", agent="vectorbench-driver"),
        entry(2, "PutObjectPart", rx=100), entry(3, "CompleteMultipartUpload"),
        entry(12, "DeleteMultipleObjects"),
        entry(22.5, "HeadBucket"),
        entry(23.6, "GetObject", tx=4),
        entry(25, "GetObject", tx=50), entry(25.5, "HeadObject"), entry(25.7, "GetObject", status=503),
        entry(27.5, "GetObject", tx=5),
        entry(29, "GetObject", tx=9), entry(30.5, "GetObject", tx=1),
        entry(33.2, "GetObject", tx=2), entry(33.5, "GetObject", tx=100), entry(33.8, "GetBucketLocation"),
        entry(25, "GetObject", bucket="other"),
        entry(25, "GetObject", trigger="internal"),
        entry(40, "GetObject"),
    ]
    r = run_account(tmp_path, events, entries)
    assert r["driver_requests"] == 1
    assert r["audit_entries"] == 16
    assert (r["load"]["requests"]["put"], r["load"]["requests"]["post"], r["load"]["bytes_in"]) == (1, 1, 100)
    assert r["load"]["by_api"] == {"PutObjectPart": 1, "CompleteMultipartUpload": 1}
    assert r["between"]["requests"]["post"] == 1
    ga, gb = r["groups"]
    assert (ga["g"], gb["g"]) == (a, b)
    assert ga["start"]["requests"]["head"] == 1
    assert (ga["first"]["requests"]["get"], ga["first"]["bytes_out"]) == (1, 4)
    p0, p1 = ga["points"]
    assert (p0["i"], p0["requests"]["get"], p0["requests"]["head"], p0["bytes_out"], p0["errors"]) == (0, 2, 1, 50, 1)
    assert (p1["i"], p1["bytes_out"]) == (1, 5)
    # the rest of group a runs until group b's engine has stopped
    assert (ga["after"]["requests"]["get"], ga["after"]["bytes_out"]) == (2, 10)
    assert gb["start"]["requests"] == dict.fromkeys(CLASSES, 0)
    assert gb["first"] is None
    # two passes of one point are one point; the gap between them is the group's rest
    (q0,) = gb["points"]
    assert (q0["requests"]["get"], q0["requests"]["other"], q0["bytes_out"]) == (1, 1, 2)
    assert gb["after"]["bytes_out"] == 100
    assert r["total"]["requests"]["get"] == 8
