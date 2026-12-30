"""GeM (bidplus.gem.gov.in) sync: every open bid for Laser's cables and conductors, split by closing date.

Runs in its own workers on V2_GEM_QUEUE (consume_gem_sync_v2), so GeM never waits behind the NIC portals or holds
them up (MD, 27-Dec-26). One job is one closing window (`closing_from` .. `closing_to`, the due date of submission):
the dashboard sends 0-6, 7-13, 14-28 and 29+ days from today. A job that reaches its time limit hands the days it has
not read to new jobs (see split_days), so it never runs long whatever the number of bids.

The list page's own data call (POST /all-bids-data, JSON, 10 bids a page) and the bid PDF are asked for as plain HTTP,
no login, no captcha. From the office server GeM answered every plain request for the list page with HTTP 200 and a page
without its form token (28 to 30-Dec-26, not one day was read), so then the page is opened in Chromium, as the GeM PDF
download does (lib/gem_pdf_downloader.py), and the same calls are made from inside it. If that page has no token either,
the error says what GeM showed. At most one call a second per worker: a public site, and it answers with an error page when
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


_TOKEN = re.compile(r"""csrf_bd_gem_nk['"]?\s*[:=]\s*['"]([a-f0-9]+)['"]""")


def _token(html: str) -> str | None:
    found = _TOKEN.search(html)
    return found.group(1) if found else None


def _shown(html: str) -> str:
    """The start of a page's words, for the error: a refusal, a notice and a changed page read differently."""
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>|<!--.*?-->|<[^>]+>", " ", html)
    return " ".join(text.split())[:150] or f"no words, {len(html)} characters"


class GemBrowser:
    """GeM's list page open in Chromium. The calls are made by the page itself, with its own cookies."""

    def __init__(self):
        from playwright.sync_api import sync_playwright

        from .lib.browser import detect_chrome_path

        self._pw = sync_playwright().start()
        self._browser = None
        try:
            self._browser = self._pw.chromium.launch(
                executable_path=detect_chrome_path(), headless=settings.HEADLESS_BROWSER, args=["--disable-dev-shm-usage"])
            self._page = self._browser.new_page()
        except BaseException:
            self.close()
            raise

    def open(self) -> tuple[int, str]:
        """(HTTP status, html), once the token is there or 15 seconds have gone by."""
        res = self._page.goto(f"{GEM_PORTAL}/all-bids", wait_until="domcontentloaded", timeout=60_000)
        until = time.monotonic() + 15
        html = self._page.content()
        while not _token(html) and time.monotonic() < until:
            self._page.wait_for_timeout(1000)
            html = self._page.content()
        return (res.status if res else 0), html

    def post(self, path: str, data: dict) -> str:
        return self._page.evaluate(
            """async ([path, data]) => (await fetch(path, {method: "POST", headers: {"X-Requested-With": "XMLHttpRequest"},
                body: new URLSearchParams(data), signal: AbortSignal.timeout(60000)})).text()""", [path, data])

    def get(self, path: str) -> bytes:
        res = self._page.request.get(f"{GEM_PORTAL}{path}", timeout=90_000)
        return res.body() if res.ok else b""

    def close(self) -> None:
        try:
            if self._browser:
                self._browser.close()
        finally:
            self._pw.stop()


class GemSite:
    """The bid list as the site's own page asks for it. One session: a cookie and the token printed in the page.
    Plain HTTP first; a list page without the token is opened in a browser, which is then kept for the rest of the job."""

    def __init__(self, session=None, pause: float = PAUSE_S, browser=GemBrowser):
        self.http, self.pause, self.token = session or requests.Session(), pause, None
        self.http.headers.update({"User-Agent": UA})
        self._new_browser, self.browser = browser, None
        self.shut = False  # the list page did not open in all its tries: the next words ask once each, so a job stays short

    def close(self) -> None:
        browser, self.browser = self.browser, None
        if browser:
            try:
                browser.close()
            except Exception as e:  # the job's bids are read: a browser that will not close does not cost them
                logger.warning("GeM's browser did not close: %s", e)

    def _open(self) -> None:
        time.sleep(self.pause)
        if not self.browser:
            res = self.http.get(f"{GEM_PORTAL}/all-bids", timeout=60)
            self.token = _token(res.text) if res.ok else None
            if self.token:
                return
            logger.info("GeM's list page without its token (HTTP %s: %s), opening it in a browser", res.status_code, _shown(res.text))
            time.sleep(self.pause)
        try:
            self.browser = self.browser or self._new_browser()
            status, html = self.browser.open()
        except Exception as e:  # Playwright's own errors: a time-out, a browser that crashed. The next try gets a new one.
            self.close()
            raise GemError(f"GeM's list page did not open in the browser ({type(e).__name__}: {str(e)[:150]})") from e
        self.token = _token(html)
        if not self.token:
            raise GemError(f"GeM's list page did not open (HTTP {status}, it shows: {_shown(html)})")

    def _ask(self, data: dict) -> dict:
        if not self.browser:
            return self.http.post(f"{GEM_PORTAL}/all-bids-data", timeout=60, headers={"X-Requested-With": "XMLHttpRequest"}, data=data).json()
        try:
            text = self.browser.post("/all-bids-data", data)
        except Exception as e:
            raise GemError(f"the search failed in the browser ({type(e).__name__}: {str(e)[:150]})") from e
        return json.loads(text)

    def bids(self, word: str, closing: tuple[date, date], page: int) -> tuple[int, list[dict]]:
        """(bids found in all, this page's bids). Tried again on an error page, a new session and a longer pause each time."""
        why = ""
        for attempt in range(1 if self.shut else TRIES):
            try:
                if not self.token:
                    self.shut = True  # until it opens
                    self._open()
                    self.shut = False
                time.sleep(self.pause)
                body = self._ask({
                    "csrf_bd_gem_nk": self.token,
                    "payload": json.dumps({
                        "page": page, "param": {"searchBid": word, "searchType": "fullText"},
                        "filter": {"bidStatusType": "ongoing_bids", "byType": "all", "highBidValue": "",
                                   "byEndDate": {"from": closing[0].isoformat(), "to": closing[1].isoformat()},
                                   "sort": "Bid-End-Date-Oldest"}})})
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
        path = f"/showbidDocument/{bid_id}"
        if self.browser:
            body = self.browser.get(path)
        else:
            res = self.http.get(f"{GEM_PORTAL}{path}", timeout=90)
            body = res.content if res.ok else b""
        return body if body.startswith(b"%PDF") else b""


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
    if site is None:  # a site of our own: closed again whatever happens, so no browser is left running
        site = GemSite()
        try:
            return scrape(closing, deadline, site, documents)
        finally:
            site.close()
    items, day = [], closing[0]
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
