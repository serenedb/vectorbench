"""`vectorbench run`: every group of a participant on one dataset size (docs/methodology.md)."""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Sequence
from typing import Any

import numpy as np
import pyarrow.parquet as pq

from . import __version__, attributes, metrics
from .engine import LoadTimeout, Participant
from .families import Family, Group
from .objstore import DEFAULT_CACHE_GIB, STORAGES, ObjectStore, Timeline, flush_page_cache
from .prepare import dataset_dir, load_manifest
from .queries import knob_names, ladder_for, ladder_points, load_blocks, resolve_block, resolve_settings, substitute_index, substitute_knobs
from .results import ResultFile, host_description, memory_cap_bytes, now_date, os_name, storage_kind, total_memory_bytes
from .workers import PassSpec, WorkerPool

log = logging.getLogger(__name__)

VIEWS = {"throughput": None, "latency": 1}  # clients: None = tier cpus
WARMUP_PER_CLIENT = 100
PASS_DEADLINE_S = 60.0
QUERY_ORDER_SEED = 20261102
PASS_MIN_QUERIES = 2000
PASSES = 1
TOTAL_BUDGET_S = 60.0
DEGENERATE_FACTOR = 10


# A time-bounded settle gives a slow group too few queries to compile anything, so it also has a
# floor: at three hundred queries per second the floor is what decides, at ten thousand the clock is.
SETTLE_MIN_QUERIES = 2000


@dataclass
class RunOptions:
    data_dir: Path
    views: list[str] = field(default_factory=lambda: ["throughput", "latency"])
    groups: list[str] | None = None  # group key filters (exact keys or "<filter>/*")
    cpuset: str | None = None
    memory: str | None = None
    tier_cpus: int = 32
    index: bool = False  # install + load
    label: str | None = None
    warmup: int = WARMUP_PER_CLIENT
    passes: int = PASSES
    deadline_s: float = PASS_DEADLINE_S
    min_queries: int = PASS_MIN_QUERIES
    total_budget_s: float = TOTAL_BUDGET_S
    query_limit: int | None = None  # use only the first N queries (development)
    # Wall-clock budget for the load recipe. A dataset that cannot be built inside it is published
    # as `load_aborted` rather than silently holding the machine for hours: at the largest sizes an
    # engine that takes a day to index has answered the question already.
    load_timeout_s: float | None = None
    # Seconds of discarded querying after each restart, before the first point of a group is
    # measured. A JVM restarted cold runs interpreted until its hot methods are compiled, and 100
    # warmup queries per client do not get it there, so without this Elasticsearch and OpenSearch
    # would be measured partly on interpreted code. Applied to every participant, because the
    # protocol has to be the same for all of them.
    settle_s: float = 3.0
    # How many group-views begin with a stop and a start. The restart exists to sample startup, and
    # sampling it once per group is both far more than a distribution needs and a third of the run:
    # measured on Elasticsearch at a million rows, 44 restarts cost 28 seconds each against 1258
    # seconds of actual measurement. After the sample is taken the engine stays up, which also means
    # every group after the first is measured warm rather than paying a cold start no deployment has.
    startup_samples: int = 5
    start_timeout_s: float = 600.0
    attach: bool = False
    dry_run: bool = False
    # Fixed query count per point by k: each point of a group times its own slice of one shuffled
    # order of the query set, so no point re-times a query an earlier point already pulled into the
    # page cache, and every query of the slice runs. No warmup, no settle. `point_cap_s` is a safety
    # net: a point that passes it is not a measurement and is left out, listed under `capped`.
    point_queries: dict[int, int] | None = None
    exact_queries: int = 4
    point_cap_s: float = 900.0
    # Empty the page cache of the engine's data before every group (Participant.evict).
    evict: bool = False
    # Where the engine keeps its data: `local`, or `s3`, a bucket the driver hands it (objstore.py,
    # docs/contracts.md section 18). s3 is a column of its own; every group begins with a restart
    # and the engine's local copies of object-store data dropped, and every request it makes to the
    # store is counted per load, group start, first query and point.
    storage: str = "local"
    # The local cache of object-store data an s3 engine may keep, GiB.
    s3_cache_gib: int = DEFAULT_CACHE_GIB


class GroundTruth:
    def __init__(self, dsdir: Path, family: Family):
        self.dsdir = dsdir
        self.family = family
        self._cache: dict[str, Any] = {}
        self._args: dict[str, dict[str, np.ndarray]] | None = None
        self._qmeta: dict[str, np.ndarray] | None = None

    def case(self, name: str) -> dict[str, np.ndarray]:
        if name not in self._cache:
            z = np.load(self.dsdir / "gt" / f"{name}.npz")
            self._cache[name] = {"ids": z["ids"], "dists": z["dists"], "matches": z["matches"]}
        return self._cache[name]

    def args(self, name: str) -> dict[str, np.ndarray]:
        if self._args is None:
            t = pq.read_table(self.dsdir / "query_args.parquet")
            cols = {c: t.column(c).to_numpy(zero_copy_only=False) for c in ("case", "qid", "v", "lo", "hi", "v2")}
            s = np.asarray(t.column("s").to_pylist(), dtype=object)
            self._args = {}
            for cname in np.unique(cols["case"]):
                m = cols["case"] == cname
                order = np.argsort(cols["qid"][m])
                self._args[str(cname)] = {k: cols[k][m][order] for k in ("v", "lo", "hi", "v2")} | {"s": s[m][order]}
        return self._args[name]

    def per_query_args(self, name: str, qsel: Sequence[int]) -> list[dict[str, Any]]:
        """Args for the selected queries, in the order the workers will use them."""
        spec = self.family.case(name)
        if not spec:
            return [{} for _ in qsel]
        a = self.args(name)
        return [attributes.args_for_query(a, i, spec) for i in qsel]


def cpu_lists(cpuset: str | None, tier_cpus: int) -> tuple[list[int] | None, list[int] | None]:
    """(engine cpus, client cpus): clients get everything outside the engine's cpuset."""
    total = list(range(os.cpu_count() or 1))
    if not cpuset:
        return None, None
    engine: list[int] = []
    for part in cpuset.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-")
            engine.extend(range(int(a), int(b) + 1))
        else:
            engine.append(int(part))
    clients = [c for c in total if c not in set(engine)]
    return engine, (clients or None)


class PlanCheckError(RuntimeError):
    pass


def check_plan(plan: str, g: Group, rules: dict[str, Any]) -> str | None:
    """settings.yml `plan_rules`: lists of substrings the EXPLAIN output must contain.
    `always` for every group, `approximate` for non-exact groups, `filtered` for filtered groups,
    `exact` for exact groups. Returns a description of the first missing item, or None."""
    kinds = ["always", "exact" if g.exact else "approximate"] + (["filtered"] if g.filter != "none" else [])
    for kind in kinds:
        for needle in rules.get(kind) or []:
            # a list entry is a set of alternatives: any one of them satisfies the rule
            alternatives = needle if isinstance(needle, (list, tuple)) else [needle]
            if not any(alt in plan for alt in alternatives):
                return f"plan does not contain {' or '.join(repr(a) for a in alternatives)}"
        for needle in rules.get(kind + "_not") or []:
            if needle in plan:
                return f"plan contains {needle!r}"
    return None


def point_slice(order: list[int], li: int, npoints: int, want: int) -> list[int]:
    """Point li's queries: slice li of the shuffled order, sized so the group's points never share a
    query, with the order's last query left out of every slice for the group's untimed first query."""
    n = max(1, min(want, (len(order) - 1) // npoints))
    return order[li * n:(li + 1) * n]


def score_pass(p: dict[str, Any]) -> dict[str, Any]:
    lat = p["latencies_ms"]
    st = metrics.stats(lat)
    qps = (lat.size / p["wall_s"]) if p["wall_s"] > 0 else None
    return {"qps": qps, "avg": st["avg"], "p50": st["p50"], "p99": st["p99"], "queries": int(lat.size), "duration": p["wall_s"], "_stats": st}


class Runner:
    def __init__(self, participant: Participant, family: Family, size: str, opts: RunOptions):
        self.p = participant
        self.family = family
        self.size = size
        self.opts = opts
        self.dataset = family.dataset_id(size)
        self.dsdir = dataset_dir(family, size, opts.data_dir)
        self.manifest = load_manifest(family, size, opts.data_dir)
        self.blocks = load_blocks(participant.query_file())
        self.gt = GroundTruth(self.dsdir, family)
        nq_all = int(self.manifest["nq"])
        # A limit selects evenly across the query set, not a prefix of it. The
        # families order their queries (wiki's come grouped by language), so a
        # prefix is one language and measures a different workload: on
        # wiki-v3-1024-1m xlang the first 300 queries ran 2.6x faster than the
        # full ten thousand, which is bias, not sampling error.
        if opts.query_limit and opts.query_limit < nq_all:
            stride = nq_all / float(opts.query_limit)
            self.qsel = [int(i * stride) for i in range(opts.query_limit)]
        else:
            self.qsel = list(range(nq_all))
        self.nq = len(self.qsel)
        self.order = [int(x) for x in np.random.default_rng(QUERY_ORDER_SEED).permutation(self.nq)]
        self.engine_cpus, self.client_cpus = cpu_lists(opts.cpuset, opts.tier_cpus)
        self.index_settings = {**resolve_settings(participant.settings, family, size)["index"], "dims": family.dims, "metric": family.metric}
        if opts.storage not in STORAGES:
            raise SystemExit(f"storage must be one of {', '.join(STORAGES)}, got {opts.storage!r}")
        if opts.storage not in participant.storages:
            raise SystemExit(f"{participant.id} has no {opts.storage} storage (settings.yml storage: {participant.storages})")
        self.env = participant.env(family, size, opts.data_dir, opts.cpuset, opts.memory, self.index_settings,
                                   storage=opts.storage, s3_cache_gib=opts.s3_cache_gib if opts.storage == "s3" else None)
        # s3: the store is set up when the run starts (a dry run touches nothing), the timeline then.
        self.store = ObjectStore(participant.id, self.dataset, opts.label) if opts.storage == "s3" else None
        self.timeline: Timeline | None = None
        self.cache_drop_warned = False

    # ----------------------------------------------------------------- plan
    def selected_groups(self) -> list[Group]:
        groups = self.family.groups(self.size)
        if not self.opts.groups:
            return groups
        sel = []
        for g in groups:
            for pat in self.opts.groups:
                if pat == g.key or (pat.endswith("/*") and g.key.rsplit("/", 1)[0] == pat[:-2]):
                    sel.append(g)
                    break
        return sel

    def plan(self) -> list[dict[str, Any]]:
        out = []
        for view in self.opts.views:
            for g in self.selected_groups():
                block = resolve_block(self.blocks, g)
                st = resolve_settings(self.p.settings, self.family, self.size, g)
                ladder = ladder_for(block, st["ladder"]) if block is not None else st["ladder"]
                pts = [{}] if g.exact else ladder_points(ladder)
                out.append({"view": view, "group": g.key, "supported": block is not None, "points": len(pts), "ladder": ladder if not g.exact else {}})
        return out

    # ------------------------------------------------------------ general
    def tl(self, ev: str, **fields: Any) -> None:
        """Mark the s3 timeline; nothing with local storage."""
        if self.timeline is not None:
            self.timeline.mark(ev, **fields)

    def connection(self) -> dict[str, Any]:
        cfg = self.p.connection(self.family, self.dataset, self.index_settings)
        if self.store is not None:
            cfg.update(storage="s3", s3=self.store.client_cfg())
        return cfg

    def header(self) -> dict[str, Any]:
        s3 = self.opts.storage == "s3"
        return {
            "participant": self.p.id,
            "name": f"{self.p.name} (s3)" if s3 else self.p.name,
            "system": self.p.system,
            "storage": self.opts.storage,
            "family": self.p.index_family,
            "version": None,
            "label": self.opts.label,
            "os": os_name(),
            "date": now_date(),
            "dataset": self.dataset,
            "tags": self.p.tags,
            "hardware": {
                "cpus": len(self.engine_cpus) if self.engine_cpus else (os.cpu_count() or 0),
                "cpuset": self.opts.cpuset,
                "memory_bytes": memory_cap_bytes(self.opts.memory) or total_memory_bytes(),
                "host": host_description(),
                "storage": storage_kind(self.opts.data_dir),
            },
            "tool_version": __version__,
            "index": {"params": self.index_settings},
        }

    def do_load(self, rf: ResultFile) -> None:
        log.info("install %s", self.p.id)
        self.p.install(self.env)
        if self.store is not None:
            # After install has stopped the old engine: nothing of the previous build stays in the
            # bucket, so the load starts from an empty prefix as it starts from an empty directory.
            self.store.wipe()
        log.info("start %s", self.p.id)
        self.p.start(self.env, timeout=self.opts.start_timeout_s)
        log.info("load %s into %s", self.dataset, self.p.id)
        self.tl("load_start")
        lr = self.p.load(self.env, timeout=self.opts.load_timeout_s)
        self.tl("load_end")
        mem = self.p.memory_peak(self.env)
        size = self.p.data_size(self.env)
        version = self.p.version(self.env)
        record = {
            "dataset": self.dataset,
            "participant": self.p.id,
            "storage": self.opts.storage,
            "load_time": lr.seconds,
            "load_phases": lr.phases,
            "disk_bytes": size,
            "disk_info": lr.info,
            "memory_peak_load": mem,
            "version": version,
            "date": now_date(),
            "index": {"params": self.index_settings},
        }
        objects: dict[str, Any] = {}
        if self.store is not None:
            # disk_bytes is what the engine keeps locally; the bucket holds the rest.
            object_bytes, object_count = self.store.usage()
            objects = {"object_bytes": object_bytes, "object_count": object_count}
            record.update(objects)
            log.info("object store: %d bytes in %d objects", object_bytes, object_count)
        self.p.load_record_path(self.dataset, self.opts.storage).write_text(json.dumps(record, indent=1))
        rf.set(version=version, load_time=lr.seconds, load_phases=lr.phases, disk_bytes=size, disk_info=lr.info,
               memory_peak={**(rf.obj.get("memory_peak") or {}), "load": mem}, **objects)
        log.info("load done in %.1fs, %s bytes on disk, peak %s bytes", lr.seconds, size, mem)

    def apply_load_record(self, rf: ResultFile) -> None:
        p = self.p.load_record_path(self.dataset, self.opts.storage)
        if not p.exists():
            raise SystemExit(f"{self.p.id}: no {self.opts.storage} load record for {self.dataset} ({p}); run with --index first")
        rec = json.loads(p.read_text())
        rf.set(version=rec.get("version"), load_time=rec.get("load_time"), load_phases=rec.get("load_phases") or {},
               disk_bytes=rec.get("disk_bytes"), disk_info=rec.get("disk_info") or {},
               memory_peak={**(rf.obj.get("memory_peak") or {}), "load": rec.get("memory_peak_load")},
               **{k: rec[k] for k in ("object_bytes", "object_count", "s3_load") if k in rec})

    # -------------------------------------------------------------- groups
    def degenerate(self, g: Group) -> str | None:
        if g.filter == "none":
            return None
        med = int(np.median(self.gt.case(g.filter)["matches"]))
        if med < DEGENERATE_FACTOR * g.k:
            return f"degenerate: median {med} matching rows < {DEGENERATE_FACTOR * g.k}"
        return None

    def timed_passes(self, pool: WorkerPool, g: Group, view: str, li: int, gid: str = "") -> tuple[list[dict[str, Any]], dict[int, list[int]] | None]:
        # The engine is warm after the first point of a group; what changes between points
        # is the search parameters, not the engine, and a full warmup at every point is the
        # single largest fixed cost on a slow group: a hundred queries per client is 3200
        # queries, which at 300 queries per second is ten seconds before anything is timed.
        pool.warmup(self.opts.warmup if li == 0 else max(1, self.opts.warmup // 10), g.k)
        passes: list[dict[str, Any]] = []
        first_ids: dict[int, list[int]] | None = None
        t_budget = time.perf_counter()
        for pi in range(self.opts.passes):
            want = self.nq if view == "throughput" else min(self.opts.min_queries, self.nq)
            spec = PassSpec(deadline_s=self.opts.deadline_s, min_queries=want, collect_ids=(pi == 0), k=g.k)
            self.tl("point_start", g=gid, i=li, p=pi)
            res = pool.run_pass(spec)
            self.tl("point_end", g=gid, i=li, p=pi)
            if pi == 0:
                first_ids = res["ids"]
            passes.append(score_pass(res))
            if time.perf_counter() - t_budget >= self.opts.total_budget_s:
                break
        return passes, first_ids

    def run_group(self, g: Group, view: str, rf: ResultFile, startups: list[float]) -> None:
        clients = VIEWS[view] or self.opts.tier_cpus
        base = {"key": g.key, "filter": g.filter, "k": g.k, "exact": g.exact, "view": view, "clients": clients}
        block = resolve_block(self.blocks, g)
        if block is None:
            rf.upsert_group({**base, "status": "unsupported"})
            return
        reason = self.degenerate(g)
        if reason:
            rf.upsert_group({**base, "status": "n/a", "reason": reason})
            return
        st = resolve_settings(self.p.settings, self.family, self.size, g)
        st["index"] = {**st["index"], "dims": self.family.dims, "metric": self.family.metric}
        try:
            block = substitute_index(block, st["index"])
        except KeyError as e:
            rf.upsert_group({**base, "status": "error", "reason": str(e)})
            return
        points = [{}] if g.exact else ladder_points(ladder_for(block, st["ladder"]))
        missing = knob_names(block) - set(points[0]) if not g.exact else set()
        if missing:
            rf.upsert_group({**base, "status": "error", "reason": f"block uses knobs {sorted(missing)} that the ladder does not define"})
            return
        # A stop and a start, while the startup sample is still being collected. An s3 engine keeps
        # what it fetched in its own memory and local copies, which nothing but a restart empties, so
        # with s3 storage every group begins with one.
        gid = f"{view}:{g.key}"
        restarted = self.store is not None or len(startups) < self.opts.startup_samples
        if restarted:
            log.info("[%s %s] restart", view, g.key)
            self.tl("cycle_start", g=gid)
            self.p.stop(self.env)
            self.tl("stopped", g=gid)
            if self.store is not None:
                self.p.drop_local_copies(self.env)
                if not flush_page_cache() and not self.cache_drop_warned:
                    log.warning("cannot drop /proc/sys/vm/drop_caches (no root, no sudo rule for tee): the "
                                "engine's local files stay in the page cache across restarts")
                    self.cache_drop_warned = True
            startups.append(self.p.start(self.env, timeout=self.opts.start_timeout_s))
            self.tl("ready", g=gid)
        startup = startups[-1] if startups else 0.0
        if self.opts.evict:
            log.info("[%s %s] evict: %s", view, g.key, self.p.evict(self.env).replace("\n", "; "))
        sliced = self.opts.point_queries is not None
        gt = self.gt.case(g.filter)
        args = self.gt.per_query_args(g.filter, self.qsel)
        pool = WorkerPool(clients, self.p.dir / "client.py", self.connection(), self.dsdir / "queries.parquet", self.family.dims, self.client_cpus, qsel=self.qsel)
        group_rec: dict[str, Any] = {**base, "status": "ok", "block": block, "startup": startup, "points": []}
        try:
            pool.set_group(args)
            for li, knobs in enumerate(points):
                text = substitute_knobs(block, knobs) if knobs else block
                pool.prepare(text)
                if li == 0:
                    plan = pool.explain(g.k)
                    if plan is not None:
                        group_rec["plan"] = plan
                        bad = check_plan(plan, g, self.p.settings.get("plan_rules") or {})
                        if bad:
                            raise PlanCheckError(bad)
                if sliced and li == 0:
                    # A filter's first query can load that field's index (Qdrant loads payload
                    # indexes lazily). That is a one-off of the engine, not of the point, so it is
                    # recorded apart, on a query outside every slice of a short group.
                    self.tl("first_start", g=gid)
                    group_rec["first_query_s"] = pool.first(self.order[-1], g.k)
                    self.tl("first_end", g=gid)
                    log.info("[%s %s] first query %.1f s", view, g.key, group_rec["first_query_s"])
                if sliced:
                    todo = point_slice(self.order, li, len(points), self.opts.exact_queries if g.exact else self.opts.point_queries[g.k])
                    n = len(todo)
                    self.tl("point_start", g=gid, i=li)
                    res = pool.run_pass(PassSpec(deadline_s=self.opts.point_cap_s, min_queries=n, collect_ids=True, k=g.k, queries=todo))
                    self.tl("point_end", g=gid, i=li)
                    if res["capped"]:
                        log.warning("[%s %s] %s capped at %.0f s after %d of %d queries", view, g.key, knobs, self.opts.point_cap_s, res["queries"], n)
                        group_rec.setdefault("capped", []).append({"ladder_index": li, "knobs": knobs, "queries": res["queries"], "of": n})
                        rf.upsert_group(group_rec)
                        continue
                    passes = [score_pass(res)]
                    first_ids = res["ids"]
                elif li == 0 and restarted and self.opts.settle_s > 0:
                    # Discarded: this is the engine reaching steady state after the restart, not a
                    # measurement of anything.
                    pool.run_pass(PassSpec(deadline_s=self.opts.settle_s,
                                           min_queries=min(SETTLE_MIN_QUERIES, self.nq),
                                           collect_ids=False, k=g.k))
                if not sliced:
                    passes, first_ids = self.timed_passes(pool, g, view, li, gid)
                best = max(passes, key=lambda x: (x["qps"] or 0.0))
                assert first_ids is not None
                qis = sorted(first_ids)
                returned = metrics.pad_ids([first_ids[q] for q in qis], g.k)
                rec = metrics.recall(returned, gt["ids"][qis], gt["dists"][qis], g.k)
                short = int(sum(1 for q in qis if len(first_ids[q]) < g.k))
                point = {
                    "ladder_index": li,
                    "knobs": knobs,
                    "recall": rec["recall"],
                    "recall_strict": rec["recall_strict"],
                    "tail": rec["tail"],
                    "short_results": short,
                    "qps": best["qps"],
                    "latency_ms": best["_stats"],
                    "queries": best["queries"],
                    "duration": best["duration"],
                    "passes": [{k: v for k, v in p.items() if k != "_stats"} for p in passes],
                }
                group_rec["points"].append(point)
                log.info("[%s %s] %s recall=%.4f qps=%.1f p50=%.2fms p99=%.2fms (%d queries, %d passes)",
                         view, g.key, knobs or "exact", rec["recall"] or 0.0, best["qps"] or 0.0, best["p50"] or 0.0, best["p99"] or 0.0, best["queries"], len(passes))
                rf.upsert_group(group_rec)
            group_rec["memory_peak"] = self.p.memory_peak(self.env)
            rf.upsert_group(group_rec)
        except PlanCheckError as e:
            log.error("[%s %s] plan check failed: %s", view, g.key, e)
            rf.upsert_group({**base, "status": "error", "reason": f"plan check failed: {e}", "plan": group_rec.get("plan"), "block": block})
        except Exception as e:  # noqa: BLE001
            log.exception("[%s %s] failed", view, g.key)
            rf.upsert_group({**base, "status": "error", "reason": str(e)[:2000], "points": group_rec.get("points", []), "plan": group_rec.get("plan")})
        finally:
            pool.close()

    # ----------------------------------------------------------------- run
    def fold_s3(self, rf: ResultFile) -> None:
        """The store's requests of this run, from its own log, into the result: per group its
        `start`, `first` and `after`, per point the requests of its timed passes with the number of
        queries they ran; the load's into the s3 load record."""
        assert self.store is not None and self.timeline is not None
        out = self.store.account(self.timeline.path)
        if out is None:
            return
        for grp in out["groups"]:
            view, key = grp["g"].split(":", 1)
            rec = rf.find_group(key, view)
            if rec is None:
                continue
            rec["s3"] = {"start": grp["start"], "first": grp["first"], "after": grp["after"]}
            counts = {pt["i"]: {k: v for k, v in pt.items() if k != "i"} for pt in grp["points"]}
            for pt in list(rec.get("points") or []) + list(rec.get("capped") or []):
                c = counts.get(pt.get("ladder_index"))
                if c is not None:
                    queries = sum(int(x.get("queries") or 0) for x in pt.get("passes") or []) or pt.get("queries")
                    pt["s3"] = {**c, "queries": queries}
        rf.set(s3_between=out["between"], s3_total=out["total"])
        if self.opts.index:
            rf.set(s3_load=out["load"])
            path = self.p.load_record_path(self.dataset, "s3")
            rec = json.loads(path.read_text())
            rec["s3_load"] = out["load"]
            path.write_text(json.dumps(rec, indent=1))

    def run(self) -> Path:
        rf = ResultFile(self.p.result_path(self.dataset, self.opts.label, self.opts.storage), self.header())
        if self.store is not None:
            self.store.setup()
            self.env.update(self.store.env())
            self.timeline = Timeline(rf.path.with_name(rf.path.stem + ".timeline.jsonl"))
            self.tl("run_start")
        if self.opts.index:
            try:
                self.do_load(rf)
            except LoadTimeout as e:
                # An honest record beats an absent one: the page shows the participant could not
                # build this dataset inside the budget, which is a result about the engine.
                log.error("%s", e)
                rf.set(load_aborted={"budget_s": e.budget, "tail": e.tail})
                self.p.stop(self.env)
                return rf.finish()
        elif not self.opts.attach:
            self.apply_load_record(rf)
        startups: list[float] = []
        mem_sections: dict[str, int] = {}
        for view in self.opts.views:
            for g in self.selected_groups():
                self.run_group(g, view, rf, startups)
                grp = rf.find_group(g.key, view)
                if grp and grp.get("memory_peak"):
                    sec = "unfiltered" if g.filter == "none" else "filtered"
                    mem_sections[sec] = max(mem_sections.get(sec, 0), int(grp["memory_peak"]))
                rf.set(startup=metrics.stats(startups), memory_peak={**(rf.obj.get("memory_peak") or {}), **mem_sections})
        if not self.opts.index:
            served = self.p.version(self.env)
            if served not in ("unknown", rf.obj.get("version")):
                rf.set(load_version=rf.obj.get("version"), version=served)
        if not self.opts.attach:
            self.tl("final_stop_start")
            self.p.stop(self.env)
            self.tl("final_stopped")
        if self.store is not None:
            self.tl("run_end")
            self.fold_s3(rf)
        path = rf.finish()
        log.info("results written to %s", path)
        return path
