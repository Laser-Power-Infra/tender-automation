"""Hourly result sync (and the live tender lists three times a day, see LIST_HOURS_UTC), in place of the Kestra flow `scheduler.sync_result` (the kestra-automation service is not deployed).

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


def pick_client_id(env_value: str | None, webhooks: list[tuple[str, list[str], bool]], event: str = "result.synced_success") -> str | None:
    """The env value if set; else the only active webhook taking `event`. Several such: None (ambiguous)."""
    if env_value and env_value.strip():
        return env_value.strip()
    takers = [cid for cid, events, active in webhooks if active and event in events]
    return takers[0] if len(takers) == 1 else None


def _client_id(env_name: str = "SYNC_RESULT_CLIENT_ID", event: str = "result.synced_success") -> str | None:
    from .models import Webhook

    rows = [(w.client_id, list(w.events or []), w.is_active) for w in Webhook.objects.all()]
    cid = pick_client_id(os.getenv(env_name), rows, event)
    if not cid:
        logger.error("Sync skipped: set %s or register exactly one active webhook for %s", env_name, event)
    return cid


# Live tender lists (list_sync, Puja 28-Dec-26): three times a working day, not every hour, because each list is one
# Excel download from the site and the lists change little within a few hours. hh:00 UTC = hh:30 IST: 09:30, 13:30, 17:30.
LIST_HOURS_UTC = (4, 8, 12)


def list_due(at: datetime) -> bool:
    """Is the run at `at` (UTC) one of the live-list hours, Monday to Saturday IST?"""
    return at.hour in LIST_HOURS_UTC and (at + timedelta(hours=5, minutes=30)).weekday() < 6


def run_forever(run_now: bool = False) -> None:
    from . import sync_result

    if run_now:
        _once(sync_result)
    while True:
        at = next_run(datetime.now(timezone.utc))
        logger.info("Next result sync at %s UTC", at.isoformat(timespec="minutes"))
        time.sleep(max(1.0, (at - datetime.now(timezone.utc)).total_seconds()))
        _once(sync_result)
        if list_due(at):
            _lists()


def _once(sync_result) -> None:
    try:
        cid = _client_id()
        if cid:
            logger.info("Result sync starting (both sources)")
            sync_result.run(cid, list(sync_result.SOURCES))  # each source reports its own failure as result.synced_failed
            logger.info("Result sync done")
    except Exception:
        logger.exception("Result sync run failed")  # the loop goes on to the next hour


def _lists() -> None:
    from . import list_sync

    try:
        cid = _client_id("LIST_SYNC_CLIENT_ID", "nic.synced_success")
        if cid:
            logger.info("Live tender list sync starting")
            list_sync.run(cid)  # each list reports its own failure as nic.synced_failed
            logger.info("Live tender list sync done")
    except Exception:
        logger.exception("Live tender list sync failed")
