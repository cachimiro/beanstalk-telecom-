"""RQ worker entrypoint."""
import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import redis
from rq import Worker, Queue

from api.config import settings

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s — %(message)s")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s — %(message)s",
)

_POLL_JOB_ID = "gcs-poll-new-recordings"
_POLL_INTERVAL = 60  # seconds


def _ensure_poll_scheduled(conn: redis.Redis) -> None:
    """Ensure a poll job is pending in the RQ scheduler on worker startup.

    Uses a Redis sentinel key to avoid scheduling a duplicate if the worker
    restarts while a poll is already queued.
    """
    from datetime import datetime, timedelta, timezone
    import uuid as _uuid

    _sentinel_key = "gcs-poll-sentinel"
    if conn.exists(_sentinel_key):
        logger.info("Poll already scheduled (sentinel present) — skipping")
        return

    q = Queue("default", connection=conn)
    run_at = datetime.now(tz=timezone.utc) + timedelta(seconds=_POLL_INTERVAL)
    job_id = f"gcs-poll-{_uuid.uuid4().hex[:8]}"
    q.enqueue_at(
        run_at,
        "worker.tasks.poll_new_recordings",
        job_id=job_id,
        job_timeout=55,
        result_ttl=120,
    )
    conn.setex(_sentinel_key, _POLL_INTERVAL + 10, job_id)
    logger.info("GCS poll scheduled in %ds (job_id=%s)", _POLL_INTERVAL, job_id)


if __name__ == "__main__":
    conn = redis.from_url(settings.REDIS_URL)
    _ensure_poll_scheduled(conn)

    queues = [Queue("default", connection=conn)]
    worker = Worker(queues, connection=conn)
    worker.work(with_scheduler=True)
