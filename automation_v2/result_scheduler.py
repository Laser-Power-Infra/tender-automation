"""Hourly result sync, in place of the Kestra flow `scheduler.sync_result` (the kestra-automation service is not deployed).

Every hour at hh:00 UTC (hh:30 IST, as the Kestra cron `0 * * * *` was) it runs sync_result.run for both sources, in this
process, and the rows go out as result.synced_* webhooks to the subscriber: SYNC_RESULT_CLIENT_ID, else the one active
webhook subscribed to result.synced_success. Run by `python manage.py schedule_result_sync_v2` (docker-compose
service automation-v2-result-schedule).
"""
import logging
import os
import time
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)


def next_run(now: datetime) -> datetime:
    """The next full hour after `now` (UTC)."""
    return now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)


def pick_client_id(env_value: str | None, webhooks: list[tuple[str, list[str], bool]]) -> str | None:
    """SYNC_RESULT_CLIENT_ID if set; else the only active webhook taking result.synced_success. Several such: None (ambiguous)."""
    if env_value and env_value.strip():
        return env_value.strip()
    takers = [cid for cid, events, active in webhooks if active and "result.synced_success" in events]
    return takers[0] if len(takers) == 1 else None


def _client_id() -> str | None:
    from .models import Webhook

    rows = [(w.client_id, list(w.events or []), w.is_active) for w in Webhook.objects.all()]
    cid = pick_client_id(os.getenv("SYNC_RESULT_CLIENT_ID"), rows)
    if not cid:
        logger.error("Result sync skipped: set SYNC_RESULT_CLIENT_ID or register exactly one active webhook for result.synced_success")
    return cid


def run_forever(run_now: bool = False) -> None:
    from . import sync_result

    if run_now:
        _once(sync_result)
    while True:
        at = next_run(datetime.now(timezone.utc))
        logger.info("Next result sync at %s UTC", at.isoformat(timespec="minutes"))
        time.sleep(max(1.0, (at - datetime.now(timezone.utc)).total_seconds()))
        _once(sync_result)


def _once(sync_result) -> None:
    try:
        cid = _client_id()
        if cid:
            logger.info("Result sync starting (both sources)")
            sync_result.run(cid, list(sync_result.SOURCES))  # each source reports its own failure as result.synced_failed
            logger.info("Result sync done")
    except Exception:
        logger.exception("Result sync run failed")  # the loop goes on to the next hour
