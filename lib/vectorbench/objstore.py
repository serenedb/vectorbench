"""s3 storage (`--storage s3`, VECTORBENCH_STORAGE=s3): the object store a participant keeps its data
in, the run's timeline, and the accounting of every request the engine makes to the store, counted
from the store's own request log by the scripts in lib/s3; docs/contracts.md section 18."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .families import REPO_ROOT

log = logging.getLogger(__name__)

STORAGES = ("local", "s3")
S3_LIB = REPO_ROOT / "lib" / "s3"
MINIO = S3_LIB / "minio"
DEFAULT_CACHE_GIB = 64
KEYS = ("ENDPOINT", "REGION", "BUCKET", "PREFIX", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "URL_STYLE")


def slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", text)


class Timeline:
    """One event per line, `{"t": <epoch seconds>, "ev": <name>, ...}`: the windows lib/s3/account.py
    splits the store's requests into. Wall-clock time, because the store stamps its log with it."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")

    def mark(self, ev: str, **fields: Any) -> None:
        with self.path.open("a") as f:
            f.write(json.dumps({"t": time.time(), "ev": ev, **fields}) + "\n")


class ObjectStore:
    """The bucket and prefix of one participant on one dataset, and the store's request count.

    Without VECTORBENCH_S3_ENDPOINT the store is the box's MinIO (lib/s3/minio), installed and
    started on first use and kept running, so a query-only run finds what the --index run loaded.
    An external endpoint takes VECTORBENCH_S3_{BUCKET,ACCESS_KEY_ID,SECRET_ACCESS_KEY} as well; its
    requests are not counted, since only the local MinIO's log is read."""

    def __init__(self, participant: str, dataset: str, label: str | None = None):
        self.participant = participant
        self.dataset = dataset
        self.label = label
        self.settings: dict[str, str] = {}
        self.local = False
        self.audit_dir: str | None = None
        self.served0 = 0

    # ---------------------------------------------------------------- setup
    def _tool_env(self) -> dict[str, str]:
        return {**os.environ, "VECTORBENCH_PYTHON": sys.executable,
                **{f"VECTORBENCH_S3_{k}": v for k, v in self.settings.items()}}

    def setup(self) -> None:
        env = {k[len("VECTORBENCH_S3_"):]: v for k, v in os.environ.items() if k.startswith("VECTORBENCH_S3_") and v}
        if not env.get("ENDPOINT"):
            run_env = {**os.environ, "VECTORBENCH_PYTHON": sys.executable}
            subprocess.run([str(MINIO), "ensure"], env=run_env, check=True)
            exports = subprocess.run([str(MINIO), "env"], env=run_env, check=True, capture_output=True, text=True).stdout
            for line in exports.splitlines():
                k, v = line.removeprefix("export ").split("=", 1)
                env[k[len("VECTORBENCH_S3_"):]] = v
            self.local = True
        self.audit_dir = env.pop("AUDIT_DIR", None)
        env.pop("CACHE_GIB", None)
        env.setdefault("REGION", "us-east-1")
        env.setdefault("URL_STYLE", "path")
        for k in ("BUCKET", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY"):
            if not env.get(k):
                raise SystemExit(f"VECTORBENCH_S3_{k} must be set with VECTORBENCH_S3_ENDPOINT")
        env.setdefault("PREFIX", "/".join(["vectorbench", slug(self.participant), self.dataset]
                                          + ([slug(self.label)] if self.label else [])))
        self.settings = {k: env[k] for k in KEYS}
        if self.local:
            self.served0 = self.requests()
        log.info("object store: %s s3://%s/%s%s", self.settings["ENDPOINT"], self.settings["BUCKET"],
                 self.settings["PREFIX"], " (local MinIO)" if self.local else "")

    def env(self) -> dict[str, str]:
        """VECTORBENCH_S3_* for the participant's scripts."""
        return {f"VECTORBENCH_S3_{k}": v for k, v in self.settings.items()}

    def client_cfg(self) -> dict[str, str]:
        """The same settings for client.py (`cfg["s3"]`), lower-case keys: an embedded engine opens
        the store from the client process."""
        return {k.lower(): v for k, v in self.settings.items()}

    # ----------------------------------------------------------------- tools
    def _s3tool(self, *args: str) -> str:
        cp = subprocess.run([sys.executable, "-I", str(S3_LIB / "s3tool.py"), *args], env=self._tool_env(),
                            capture_output=True, text=True)
        if cp.stderr.strip():
            log.info("%s", cp.stderr.strip())
        if cp.returncode != 0:
            raise RuntimeError(f"s3tool {' '.join(args)} failed: {cp.stderr.strip()[-2000:]}")
        return cp.stdout

    def wipe(self) -> None:
        self._s3tool("wipe", self.settings["PREFIX"] + "/")

    def usage(self) -> tuple[int, int]:
        """(bytes, objects) under the prefix."""
        size, count = self._s3tool("usage", self.settings["PREFIX"] + "/").split()
        return int(size), int(count)

    def requests(self) -> int:
        """The local MinIO's own count of the S3 requests it served since it started."""
        cp = subprocess.run([str(MINIO), "requests"], env=self._tool_env(), check=True, capture_output=True, text=True)
        return int(cp.stdout.strip() or 0)

    # ------------------------------------------------------------- counting
    def account(self, timeline: Path) -> dict[str, Any] | None:
        """The store's requests of this run, split into the timeline's windows, checked against the
        store's own count. None when the store is not the local MinIO."""
        if not self.local:
            log.warning("requests are counted from the local MinIO's log only; this run's counts stay empty")
            return None
        subprocess.run([str(MINIO), "drain"], env=self._tool_env(), check=True)
        cp = subprocess.run([sys.executable, "-I", str(S3_LIB / "account.py"), str(timeline), str(self.audit_dir),
                             self.settings["BUCKET"]], capture_output=True, text=True, check=True)
        out = json.loads(cp.stdout)
        served = self.requests() - self.served0
        if served != out["audit_entries"]:
            log.warning("MinIO served %d requests in this run but logged %d: the counts are incomplete",
                        served, out["audit_entries"])
        total = out["total"]
        log.info("s3 requests: %s, in %d B, out %d B", json.dumps(total["requests"], separators=(",", ":")),
                 total["bytes_in"], total["bytes_out"])
        return out


def flush_page_cache() -> bool:
    """Drop the page cache: directly as root, else through a sudo rule
    that allows `tee /proc/sys/vm/drop_caches`. False when neither works."""
    os.sync()
    try:
        with open("/proc/sys/vm/drop_caches", "w") as f:
            f.write("3\n")
        return True
    except OSError:
        pass
    cp = subprocess.run(["sudo", "-n", "tee", "/proc/sys/vm/drop_caches"], input="3\n", text=True,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return cp.returncode == 0
