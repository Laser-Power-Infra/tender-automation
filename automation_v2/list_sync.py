"""Live tenders from TenderTiger / Tender247 (Puja, 28-Dec-26): until now these two sites gave only tender results; now
their own lists of today's tenders come in too, Indian (Domestic) and Global (Export), for Laser's cables and conductors.

Each list is the site's Excel download (lib/list_scrapers.py). Rows go out as nic.synced_* webhooks, the NIC envelope
and field names, with "source" Tender247 / TenderTiger and "market" Domestic / Export, so the dashboard stores them,
matches them by reference number against tenders it already has from GeM, NIC or the other site, and sends the new
ones to the AI relevance check like every other tender. The word filter is GeM's (gem_sync.our_items): the lists hold
every trade's tenders, and only cables and conductors of ours are sent. In doubt the AI judges.

No DB. Values are taken only from the file: a column that is not there stays empty. An export tender's value is in its
own currency, so it is never put in the rupee field; it goes in "Value (as listed)".
"""
import asyncio
import logging
import os
import re
import threading

from django.conf import settings

from .gem_sync import our_items
from .lib import list_scrapers as ls
from .lib.result_scrapers import _cr_to_number, _iter_rows

logger = logging.getLogger(__name__)
_run_lock = threading.Lock()  # one list sync at a time: the portal logins and download names are shared

PORTALS = {"Tender247": "https://www.tender247.com", "TenderTiger": "https://www.tendertiger.com"}
MARKETS = ("Domestic", "Export")

# header names, lowercase; exact names first, then a header that contains one of them
HEADERS = {
    "ref": ["tender reference no", "actual tender number", "tender ref no", "reference no", "ref no", "tender no", "tender number"],
    "site_id": ["tid no", "tid", "t247 id", "tender id", "tiger id"],
    "brief": ["tender brief", "tender description", "work description", "description", "tender title", "title", "brief", "item"],
    "org": ["organization", "organisation", "tender authority", "authority", "purchaser", "department", "buyer"],
    "value": ["tender value", "estimated cost", "estimated value", "tender amount", "value"],
    "emd": ["emd", "earnest money"],
    "fee": ["document fee", "tender fee", "doc fee"],
    "deadline": ["due date", "bid submission end date", "closing date", "last date", "bid end date", "submission date", "end date"],
    "published": ["published date", "publish date", "posting date", "start date"],
    "location": ["location", "state", "city", "place"],
    "country": ["country"],
    "currency": ["currency"],
}
_CONDUCTOR = re.compile(r"conductor|\bacsr\b|\baaac\b|\bhtls\b|\bal-?59\b", re.I)


def _columns(header_row) -> dict[str, int]:
    names = [str(c).strip().lower() if c is not None else "" for c in header_row]
    out: dict[str, int] = {}
    for key, wanted in HEADERS.items():
        exact = next((names.index(w) for w in wanted if w in names), None)
        if exact is None:
            exact = next((i for w in wanted for i, n in enumerate(names) if n and w in n and i not in out.values()), None)
        if exact is not None:
            out[key] = exact
    return out


def read_list(path, source: str, market: str) -> list[dict]:
    """The Excel's rows as tenders in the NIC sync shape; rows without a reference number or not ours are left out."""
    rows = _iter_rows(path)
    head = next(rows, None)
    if head is None:
        return []
    col = _columns(head)
    if "ref" not in col or "brief" not in col:
        raise ValueError(f"{source} {market} list: reference or description column missing, headers={[h for h in head if h]}")

    def cell(r, key) -> str:
        i = col.get(key)
        return re.sub(r"\s+", " ", str(r[i])).strip() if i is not None and i < len(r) and r[i] is not None else ""

    out, seen = [], set()
    for r in rows:
        if not r:
            continue
        ref = re.split(r"<br\s*/?>", cell(r, "ref"), flags=re.I)[0].strip()
        brief = cell(r, "brief")
        if not ref or ref.lower() in seen or not our_items(brief):
            continue
        seen.add(ref.lower())
        raw_value = cell(r, "value")
        in_rupees = market == "Domestic" and cell(r, "currency").strip(" ₹").upper() in ("", "INR", "RS", "RS.")
        rupee_value = _cr_to_number(raw_value) if in_rupees else ""
        place = ", ".join(v for v in (cell(r, "location"), cell(r, "country")) if v)
        out.append({
            "category": "Manufacturing", "sub_category": "Conductors" if _CONDUCTOR.search(brief) else "Cables",
            "keyword": f"{source} {market} list", "source": source, "market": market,
            "reference_no": ref, "Tender ID": ref, "site_id": cell(r, "site_id") or None,
            "Tender Title": brief, "Work Description": brief,
            "Organisation Chain": cell(r, "org"),
            "Tender Value in ₹": rupee_value,
            "Value (as listed)": raw_value,
            "Currency": cell(r, "currency"),
            "EMD Amount in ₹": _cr_to_number(cell(r, "emd")) if in_rupees else "",
            "Tender Fee in ₹": _cr_to_number(cell(r, "fee")) if in_rupees else "",
            "Bid Submission End Date": cell(r, "deadline"),
            "Published Date": cell(r, "published"),
            "Location": place,
            "Tenders Documents": [],
        })
    return out


def _download(source: str):
    if source == "Tender247":
        return ls.download_247_list, settings.TENDER247_EMAIL, settings.TENDER247_PASSWORD
    return ls.download_tiger_list, settings.TENDER_TIGER_EMAIL, settings.TENDER_TIGER_PASSWORD


def scrape(source: str, market: str) -> list[dict]:
    download, email, password = _download(source)
    if not email or not password:
        raise ValueError(f"{source} login is not configured on the server")
    asyncio.set_event_loop(asyncio.new_event_loop())  # same as sync_result: a fresh loop per Playwright run
    path = download(email, password, market)
    try:
        return read_list(path, source, market)
    finally:
        os.remove(path)


def run(client_id: str, sources=tuple(PORTALS), markets=MARKETS) -> None:
    """One nic.synced_* event per list (source x market); a list that fails does not stop the others."""
    from . import dispatch

    with _run_lock:
        for source in sources:
            for market in markets:
                try:
                    with dispatch.job_events("nic.synced", client_id, type="NIC_SYNC", portal=PORTALS[source]) as outcome:
                        tenders = scrape(source, market)
                        logger.info("%s %s list: %s tenders of ours", source, market, len(tenders))
                        outcome.succeed(tenders)
                except Exception:
                    logger.exception("%s %s list failed", source, market)  # already reported as nic.synced_failed
