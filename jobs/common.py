"""Job bookkeeping: every run is recorded in job_runs (feeds the UI freshness badges)."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime

from core import egress
from core.db.models import JobRun
from core.db.session import session_scope

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@contextmanager
def job_run(name: str) -> Iterator[list[str]]:
    """Yields a list to collect warnings; stores status ok/failed with the warnings or error.

    The process may only reach the hosts registered for this job in core.egress.CONNECTIONS.
    """
    egress.install(egress.hosts_for(name))
    blocked_before = len(egress.blocked_attempts())
    with session_scope() as s:
        run = JobRun(job=name, started_at=datetime.now(), status="running")
        s.add(run)
        s.flush()
        run_id = run.id
    warnings: list[str] = []
    try:
        yield warnings
    except Exception as exc:
        with session_scope() as s:
            run = s.get(JobRun, run_id)
            run.status, run.finished_at, run.error = "failed", datetime.now(), repr(exc)[:2000]
        raise
    warnings += [f"EGRESS BLOCKED: {t}" for t in egress.blocked_attempts()[blocked_before:]]
    with session_scope() as s:
        run = s.get(JobRun, run_id)
        run.status, run.finished_at = "ok", datetime.now()
        run.error = "\n".join(warnings)[:2000] or None
