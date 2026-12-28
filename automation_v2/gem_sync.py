"""GeM (bidplus.gem.gov.in) sync: every open bid for Laser's cables and conductors, split by closing date.

Runs in its own workers on V2_GEM_QUEUE (consume_gem_sync_v2), so GeM never waits behind the NIC portals or holds
them up (MD, 27-Dec-26). One job is one closing window (`closing_from` .. `closing_to`, the due date of submission):
the dashboard sends 0-6, 7-13, 14-28 and 29+ days from today. A job that reaches its time limit hands the days it has
not read to new jobs (see split_days), so it never runs long whatever the number of bids.

No browser: the list page's own data call (POST /all-bids-data, JSON, 10 bids a page) and the bid PDF are plain HTTP,
no login, no captcha. At most one call a second per worker: a public site, and it answers with an error page when
asked faster (seen 27-Dec-26). GeM's search is loose ("Power Cable" found 4,498 bids, most of them not cables), so the
words are few and wide, and `our_items` keeps only bids that name a cable or conductor of ours. The AI relevance check
judges those afterwards; in doubt a bid is kept.

Tenders go out as nic.synced_* webhooks, the NIC envelope and field names, "source": "GeM".
"""
import json
import logging
import os
import re
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

import requests
from django.conf import settings

sys.path.insert(0, str(Path(__file__).parent / "nic_automation" / "src"))
from nic_automation.scraper import is_excluded, today_ist  # noqa: E402

logger = logging.getLogger(__name__)

GEM_PORTAL = "https://bidplus.gem.gov.in"
SEARCHES = [("Cables", "cable"), ("Cables", "XLPE"), ("Conductors", "conductor"), ("Conductors", "ACSR"),
            ("Conductors", "AAAC"), ("Conductors", "HTLS")]
PER_PAGE = 10
PAUSE_S = 1.0
TRIES = 4
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"


def is_gem(portal: str) -> bool:
    return urlparse(portal).netloc.lower().endswith("gem.gov.in")


# ---------------------------------------------------------------- which bids are ours
# An item that only goes with a cable, or is a kind Laser does not make.
_NOT_OURS = re.compile(
    r"joint|terminat|terminal|\bkits?\b|gland|\blugs?\b|clamp|insulator|fitting|connector|jumper|suitable for (acsr|aaac|htls)"
    r"|flexible|optic|\bofc\b|coaxial|telephone|communication|\bcat ?-?[56]|instrument|submers|solar|\b694\b|weld|tester|locator|vehicle", re.I)
_OURS = re.compile(
    r"\bxlpe\b|\b7098\b|\b1554\b|\barmou|\bacsr\b|\baaac\b|\bal-?59\b|\bhtls\b|\bcovered conductor|\bover ?head\b.*\bconductor|\bconductors?\b.*\bover ?head\b"
    r"|\b(power|control|signal\w*|service|aerial|bunched|abc?|ht|lt|ug|under ?ground|high tension|low tension|alumin\w*|\d+(\.\d+)? ?kv)\b[^,]*\bcables?\b"
    r"|\bcables?\b[^,]*\b(alumin\w*|\d+(\.\d+)? ?kv|under ?ground|aerial|bunched)\b"
    # conductors written out in full, as GeM's category names do: ACSR, AAAC, IS 398
    r"|\balumin\w* conductors?,? (galvani[sz]ed )?steel reinforced|\ball alumin\w* alloy conductors?|\bis ?:? ?398\b"
    # a cable named only by its size: "Cable 4 core 25 sqmm", "3.5 Core 300 Sq mm LT cable"
    r"|\b\d+(\.\d+)? ?(c|cores?)\b[^,]*\bcables?\b|\bcables?\b[^,]*\b(\d+(\.\d+)? ?(c|cores?)\b|sq\.? ?mm|mm2)", re.I)


def our_items(text: str | None) -> bool:
    """Does the bid's item list name a cable or conductor of ours, accessories and other kinds left aside?"""
    return bool(_OURS.search(",".join(i for i in (text or "").split(",") if not _NOT_OURS.search(i))))


# ---------------------------------------------------------------- GeM's list
class GemError(Exception):
    pass


class GemSite:
    """The bid list as the site's own page asks for it. One session: a cookie and the token printed in the page."""

    def __init__(self, session=None, pause: float = PAUSE_S):
        self.http, self.pause, self.token = session or requests.Session(), pause, None
        self.http.headers.update({"User-Agent": UA})

    def _open(self) -> None:
        time.sleep(self.pause)
        res = self.http.get(f"{GEM_PORTAL}/all-bids", timeout=60)
        found = re.search(r"csrf_bd_gem_nk'\s*:\s*'([a-f0-9]+)'", res.text) if res.ok else None
        if not found:
            raise GemError(f"GeM's list page did not open (HTTP {res.status_code})")
        self.token = found.group(1)

    def bids(self, word: str, closing: tuple[date, date], page: int) -> tuple[int, list[dict]]:
        """(bids found in all, this page's bids). Tried again on an error page, a new session and a longer pause each time."""
        why = ""
        for attempt in range(TRIES):
            try:
                if not self.token:
                    self._open()
                time.sleep(self.pause)
                res = self.http.post(f"{GEM_PORTAL}/all-bids-data", timeout=60, headers={"X-Requested-With": "XMLHttpRequest"}, data={
                    "csrf_bd_gem_nk": self.token,
                    "payload": json.dumps({
                        "page": page, "param": {"searchBid": word, "searchType": "fullText"},
                        "filter": {"bidStatusType": "ongoing_bids", "byType": "all", "highBidValue": "",
                                   "byEndDate": {"from": closing[0].isoformat(), "to": closing[1].isoformat()},
                                   "sort": "Bid-End-Date-Oldest"}})})
                body = res.json()
                if body.get("code") == 404:  # "No data found"
                    return 0, []
                found = body["response"]["response"]
                return int(found["numFound"]), found["docs"]
            except (requests.RequestException, ValueError, KeyError, TypeError, GemError) as e:
                why = f"{type(e).__name__}: {e}"
                self.token = None
                self.http.cookies.clear()
                time.sleep(self.pause * 5 * (attempt + 1))
        raise GemError(f"GeM did not answer for {word}, page {page}: {why}")

    def pdf(self, bid_id) -> bytes:
        time.sleep(self.pause)
        res = self.http.get(f"{GEM_PORTAL}/showbidDocument/{bid_id}", timeout=90)
        return res.content if res.ok and res.content.startswith(b"%PDF") else b""


def _one(doc: dict, *keys: str):
    for key in keys:
        value = doc.get(key)
        value = value[0] if isinstance(value, list) and value else value
        if value not in (None, "", []):
            return value
    return None


def _when(doc: dict, key: str) -> str | None:
    """GeM writes India time with a "Z": 2026-12-28T20:00:00Z is 8 pm IST. Sent as the portals print it."""
    try:
        return datetime.strptime(str(_one(doc, key))[:19], "%Y-%m-%dT%H:%M:%S").strftime("%d-%b-%Y %I:%M %p")
    except ValueError:
        return None


def to_tender(doc: dict, sub: str, word: str) -> dict:
    """A bid of the list in the NIC sync's tender shape."""
    bid, bid_id = str(_one(doc, "b_bid_number") or ""), _one(doc, "b_id")
    items, quantity = _one(doc, "bd_category_name", "b_category_name"), _one(doc, "b_total_quantity")
    brief = f"{items} | quantity - {quantity}" if quantity is not None else items
    return {
        "category": "Manufacturing", "sub_category": sub, "keyword": word, "source": "GeM",
        "reference_no": bid, "id": bid, "bid_id": bid_id,
        "href": f"{GEM_PORTAL}/showbidDocument/{bid_id}" if bid_id else None,
        "Tender ID": bid,
        "Tender Title": items, "Work Description": brief,
        "Quantity": None if quantity is None else str(quantity),
        "Organisation Chain": "||".join(str(v) for v in (_one(doc, "ba_official_details_deptName"), _one(doc, "ba_official_details_minName")) if v),
        "Published Date": _when(doc, "final_start_date_sort"),
        "Bid Submission End Date": _when(doc, "final_end_date_sort"),
        "Tenders Documents": [],
    }


def _documents(site: GemSite, tender: dict) -> list[dict]:
    """The bid PDF on S3. One already there from an earlier run is not downloaded again. [] if it could not be had."""
    from .lib.file_storage import file_storage

    if not tender["bid_id"]:
        return []
    name = f"{tender['reference_no'].replace('/', '-')}.pdf"
    try:
        kept = file_storage.find(name, reference_no=tender["reference_no"])
        if kept:
            return [{"type": "Tender Document", "name": name, "size_kb": str(round(kept["size"] / 1024)), "url": kept["url"]}]
        body = site.pdf(tender["bid_id"])
        if not body:
            return []
        folder = settings.TENDER_PARSING_TEMP_DIR or tempfile.gettempdir()
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, name)
        with open(path, "wb") as f:
            f.write(body)
        try:
            url = file_storage.upload(path, reference_no=tender["reference_no"])["url"]
        finally:
            os.remove(path)
        return [{"type": "Tender Document", "name": name, "size_kb": str(round(len(body) / 1024)), "url": url}]
    except Exception as e:  # a PDF is a bonus: never lose the tender for it
        logger.warning("GeM %s: PDF not stored: %s", tender["reference_no"], e)
        return []


# ---------------------------------------------------------------- one job
def scrape(closing: tuple[date, date], deadline: float | None = None, site: GemSite | None = None, documents=_documents) -> tuple[list[dict], date | None]:
    """(one item per closing day read, the first day left over). Day by day, nearest first; the time limit is looked at
    between days, so a job always finishes at least one day and what it hands on is whole days."""
    site, items, day = site or GemSite(), [], closing[0]
    while day <= closing[1]:
        if deadline is not None and items and time.monotonic() > deadline:
            return items, day
        # the last window is open ended: one item for all of it, few bids close that far away
        until = closing[1] if (closing[1] - day).days > 31 else day
        item = {"portal": GEM_PORTAL, "day": day, "tenders": [], "error": None}
        items.append(item)
        seen: set[str] = set()
        errors: list[str] = []
        for sub, word in SEARCHES:
            # one word GeM did not answer for does not cost the others: before, a failed "cable" search skipped the
            # conductor words for the whole day
            try:
                page, read, found = 1, 0, 1
                while read < found:
                    found, docs = site.bids(word, (day, until), page)
                    if not docs:
                        break
                    read, page = read + len(docs), page + 1
                    for doc in docs:
                        if "/R/" in str(_one(doc, "b_bid_number")):  # a reverse auction: only who already bid is in it,
                            continue  # and its dates are not the tender's
                        tender = to_tender(doc, sub, word)
                        ref, brief = tender["reference_no"], tender["Tender Title"]
                        if not ref or ref in seen or not our_items(brief) or is_excluded(brief or ""):
                            continue
                        seen.add(ref)
                        tender["Tenders Documents"] = documents(site, tender)
                        item["tenders"].append(tender)
            except GemError as e:  # what was read is kept and sent
                errors.append(str(e))
        item["error"] = "; ".join(errors) or None
        logger.info("GeM closing %s: %s bids of ours%s", day, len(item["tenders"]), f", {item['error']}" if item["error"] else "")
        day = until + timedelta(days=1)
    return items, None


def split_days(start: date, end: date, parts: int) -> list[tuple[date, date]]:
    """The days left over, shared out between `parts` new jobs, nearest closing dates first."""
    days = (end - start).days + 1
    if days > 31:  # the open-ended last window is one search, not worth splitting
        return [(start, end)]
    size = -(-days // max(1, min(parts, days)))
    return [(start + timedelta(days=i), min(end, start + timedelta(days=i + size - 1))) for i in range(0, days, size)]


def run(client_id: str | None, job) -> list[dict]:
    """One GeM job: read, send one webhook per closing day, return the jobs for the days not reached."""
    from . import dispatch

    closing = (max(job.closing_from, today_ist()), job.closing_to)
    items, left = scrape(closing, time.monotonic() + job.split_minutes * 60)
    for it in items:
        with dispatch.job_events("nic.synced", client_id, type="NIC_SYNC", portal=GEM_PORTAL) as outcome:
            if it["error"]:
                logger.warning("GeM closing %s: %s", it["day"], it["error"])
            # bids already read are sent as found even when GeM stopped answering half way: a failed event is only logged
            if it["error"] and not it["tenders"]:
                outcome.fail(it["error"], [])
            else:
                outcome.succeed(it["tenders"])
    if left is None:
        return []
    return [{"client_id": client_id, "closing_from": a.isoformat(), "closing_to": b.isoformat(),
             "split_minutes": job.split_minutes, "parts": job.parts} for a, b in split_days(left, closing[1], job.parts)]
