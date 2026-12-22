"""Stand-alone worker process: `python -m app.worker`. Run as many replicas as the load needs; each leases jobs
from the shared database (SKIP LOCKED on PostgreSQL), keeps its working files in a private scratch directory, and
exits cleanly on SIGTERM after finishing the claims in flight. Also runs the periodic housekeeping."""
from __future__ import annotations

import logging
import signal
import threading
import time

from .config import get_settings
from .pipeline import Worker, build_context
from .soap import reconcile_pending

log = logging.getLogger("worker")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    st = get_settings()
    ctx = build_context(st)
    worker = Worker(ctx)
    worker.start()
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    log.info("worker up: %d threads, database=%s, blobs=%s", worker.n, "postgresql" if ctx.repo.pg else "sqlite", st.blob_backend)
    last_ret = last_rec = 0.0
    while not stop.wait(5):
        now = time.time()
        if ctx.core is not None and now - last_rec > 300:                       # settle uncertain SOAP pushes
            last_rec = now
            try:
                reconcile_pending(ctx.repo, ctx.core)
            except Exception as e:
                log.warning("reconcile failed: %s", e)
        if st.retention_interval_h > 0 and now - last_ret > st.retention_interval_h * 3600:
            last_ret = now
            try:
                from .retention import run_retention
                log.info("retention: %s", run_retention(ctx))
            except Exception as e:
                log.warning("retention failed: %s", e)
    log.info("draining")
    worker.stop()
    worker.join(120)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
