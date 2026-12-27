"""Scrape NIC eProcure portals for every configured keyword and send each keyword's tenders as one
nic.synced_* webhook to the job's client_id. Then, per portal, the "Tenders by Organisation" flow finds
tenders whose title is just their reference number (keyword search can't find those) and sends one
nic.synced_* per organisation. Jobs come from V2_SYNC_QUEUE (consume_tender_sync_v2).
"""
import logging
import sys
import time
from pathlib import Path

from django.conf import settings

from . import dispatch

sys.path.insert(0, str(Path(__file__).parent / "nic_automation" / "src"))
from nic_automation.org_scraper import Split, scrape_untitled  # noqa: E402
from nic_automation.scraper import log_summary, published_window, scrape, window_label  # noqa: E402

logger = logging.getLogger(__name__)


def _send(client_id: str, items: list[dict]) -> None:
    """One event per item: data = {"type": "NIC_SYNC", "portal", "result": [tenders], "error"}."""
    for it in items:
        with dispatch.job_events("nic.synced", client_id, type="NIC_SYNC", portal=it["portal"]) as outcome:
            if it["error"]:
                outcome.fail(it["error"], it["tenders"])
            else:
                outcome.succeed(it["tenders"])


def _shares(items: list, parts: int) -> list[list]:
    """`items` in at most `parts` shares, in order."""
    size = -(-len(items) // max(1, min(parts, len(items) or 1)))
    return [items[i:i + size] for i in range(0, len(items), size)]


def run_part(client_id: str, job) -> list[dict]:
    """One queue job with a time limit (job.split_minutes): search until it is reached, then return the jobs that carry on.

    A whole-portal job searches the keywords and puts its organisation flow and its other portals into jobs of their own. Keywords not reached are shared out between `parts` jobs; the organisation walk is one list read in
    order, so it carries on as one job that knows which organisations are done. A search is never dropped for being long."""
    limit = time.monotonic() + job.split_minutes * 60
    base = {"client_id": client_id, "days": job.days, "split_minutes": job.split_minutes, "parts": job.parts}
    portal, more = job.portals[0], []
    if job.flow is None:
        more.append({**base, "portals": [portal], "flow": "organisations"})
    more += [{**base, "portals": [p]} for p in job.portals[1:]]
    started, items, crashed = time.monotonic(), [], []
    keywords = job.flow != "organisations"
    split = None if keywords else Split(limit, job.done)
    try:
        if keywords:
            items = scrape([portal], headless=settings.HEADLESS_BROWSER, days=job.days, only=job.keywords, deadline=limit)
        else:
            items = scrape_untitled(portal, headless=settings.HEADLESS_BROWSER, days=job.days, split=split)
    except Exception as e:  # browser crash etc.: reported, and the other jobs go on
        logger.exception("NIC %s scrape crashed portal=%s", job.flow or "keywords", portal)
        crashed.append(f"scrape crashed: {type(e).__name__}: {e}")
        dispatch.emit(client_id, "nic.synced_failed",
                      {"type": "NIC_SYNC", "portal": portal, "result": None, "error": f"{type(e).__name__}: {e}"})
    left = [(i["category"], i["sub_category"], i["keyword"]) for i in items if i.get("left")]
    read = [i for i in items if not i.get("left")]
    _send(client_id, read)
    more += [{**base, "portals": [portal], "flow": "keywords", "keywords": share} for share in _shares(left, job.parts)] if left else []
    if split and split.left:
        more.append({**base, "portals": [portal], "flow": "organisations", "done": sorted(split.done)})
    log_summary(portal, read if keywords else [], [] if keywords else read, window_label(published_window(job.days)),
                (time.monotonic() - started) / 60, crashed)
    return more


def run(client_id: str, portals: list[str], days: int = 0) -> None:
    """`days`: older days to include besides today (0 = tenders e-Published today only), for both flows."""
    # Same design as fetch.py / sync_result.py: the webhook goes out after the browser is closed.
    # Inside sync_playwright the thread runs an asyncio loop, and Django refuses DB queries (the webhook
    # lookup) there with SynchronousOnlyOperation. So: scrape one portal, close its browser, send its results.
    for portal in portals:
        started, got, crashed = time.monotonic(), {}, []
        for flow, step in (("keywords", lambda: scrape([portal], headless=settings.HEADLESS_BROWSER, days=days)),
                           ("by organisation",
                            lambda: scrape_untitled(portal, headless=settings.HEADLESS_BROWSER, days=days))):
            try:
                items = step()
            except Exception as e:  # browser crash etc.: report it for this portal and go on
                logger.exception("NIC %s scrape crashed portal=%s", flow, portal)
                crashed.append(f"{flow}: scrape crashed: {type(e).__name__}: {e}")
                dispatch.emit(client_id, "nic.synced_failed",
                              {"type": "NIC_SYNC", "portal": portal, "result": None, "error": f"{type(e).__name__}: {e}"})
                continue
            got[flow] = items
            _send(client_id, items)
        log_summary(portal, got.get("keywords", []), got.get("by organisation", []),
                    window_label(published_window(days)), (time.monotonic() - started) / 60, crashed)
