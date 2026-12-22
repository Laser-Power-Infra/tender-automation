"""GeM (bidplus.gem.gov.in) keyword sync: the GeM side of the sync job.

A sync job whose `portals` lists a GeM address (https://gem.gov.in or https://bidplus.gem.gov.in) runs this in
place of the NIC flows (nic_sync.run routes it). Per keyword in GEM_CATEGORY_CONFIG: search "All Bids" (ongoing
bids), sort by Bid Start Date, latest first, read every bid that started in the date window, download its bid
PDF, upload it to S3. One nic.synced_* webhook per keyword, the same envelope and the same tender fields as the
NIC sync ("Tender ID", "Work Description", ...), with "source": "GeM" and the portal https://bidplus.gem.gov.in.

GeM needs no captcha or login for the bid list and the bid PDF. The list page shows 10 bids, with
"Prev 1 2 ... Next" links (#light-pagination). Card layout checked on the live site 18-Dec-2026:
  div.card > div.block_header a.bid_no_hover (bid no; an RA card has a second one, GEM/yyyy/R/...)
           > div.card-body: Items (a[data-content] = full text), Quantity, Department Name And Address,
             span.start_date / span.end_date ("18-12-2026 5:00 PM", India time)
"""
import logging
import os
import sys
import tempfile
import time
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse

from django.conf import settings

sys.path.insert(0, str(Path(__file__).parent / "nic_automation" / "src"))
from nic_automation.scraper import is_excluded, published_window  # noqa: E402
from nic_automation.target_websites import GEM_CATEGORY_CONFIG  # noqa: E402

logger = logging.getLogger(__name__)

GEM_PORTAL = "https://bidplus.gem.gov.in"
LIST_URL = f"{GEM_PORTAL}/all-bids"
MAX_PAGES = 60  # 600 bids per keyword: far more than one day brings; stops a run that never ends
PAGE_WAIT_MS = 20000


def is_gem(portal: str) -> bool:
    return urlparse(portal).netloc.lower().endswith("gem.gov.in")


def start_date(text: str | None) -> date | None:
    """Date part of a GeM card date like "18-12-2026 5:00 PM"; None if it can't be read."""
    try:
        return datetime.strptime((text or "").split()[0], "%d-%m-%Y").date()
    except (ValueError, IndexError):
        return None


assert start_date("18-12-2026 5:00 PM") == date(2026, 12, 18)
assert start_date(" 01-12-2026 1:07 PM ") == date(2026, 12, 1)
assert start_date("") is None and start_date(None) is None and start_date("NA") is None
assert is_gem("https://gem.gov.in") and is_gem("https://bidplus.gem.gov.in/all-bids") and not is_gem("https://wbtenders.gov.in")


# Each card of the list page as plain values, read in one call.
_CARDS_JS = """() => [...document.querySelectorAll('div.card')].filter(c => c.querySelector('a.bid_no_hover')).map(c => {
  const links = [...c.querySelectorAll('a.bid_no_hover')];
  const field = (label) => {
    const row = [...c.querySelectorAll('div.row')].find(r => {
      const s = r.querySelector('strong'); return s && s.textContent.trim().toLowerCase().startsWith(label);
    });
    if (!row) return null;
    const s = row.querySelector('strong');
    return row.textContent.replace(s.textContent, '').replace(/\\s+/g, ' ').trim() || null;
  };
  const items = c.querySelector('a[data-content]');
  const deptCol = [...c.querySelectorAll('div.card-body div[class*="col-"]')].find(d => /department/i.test(d.textContent));
  const deptRows = deptCol ? [...deptCol.querySelectorAll(':scope > div.row')] : [];
  return {
    bid_no: links[0].textContent.trim(),
    href: links[0].getAttribute('href'),
    ra_no: links.length > 1 ? links[1].textContent.trim() : null,
    items: items ? (items.getAttribute('data-content') || items.textContent).trim() : field('items'),
    quantity: field('quantity'),
    department: deptRows.length > 1 ? deptRows.slice(1).map(r => r.innerText.replace(/\\s+/g, ' ').trim()).join(', ') : null,
    start: (c.querySelector('span.start_date') || {}).textContent || null,
    end: (c.querySelector('span.end_date') || {}).textContent || null,
  };
})"""


def to_tender(card: dict, category: str, sub: str, keyword: str) -> dict:
    """A GeM card in the NIC sync's tender shape (the webhook receivers read these keys)."""
    bid = card["bid_no"]
    return {
        "category": category, "sub_category": sub, "keyword": keyword, "source": "GeM",
        "reference_no": bid, "id": bid, "href": urljoin(GEM_PORTAL, card["href"]) if card.get("href") else None,
        "Tender ID": bid,
        "RA No": card.get("ra_no"),
        "Tender Title": card.get("items"),
        "Work Description": card.get("items"),
        "Quantity": card.get("quantity"),
        "Organisation Chain": card.get("department"),
        "Published Date": (card.get("start") or "").strip() or None,
        "Bid Submission End Date": (card.get("end") or "").strip() or None,
        "Tenders Documents": [],
    }


def _download_pdf(page, tender: dict) -> list[dict]:
    """The bid PDF behind the bid-no link, uploaded to S3. [] if it could not be had (the tender is still sent)."""
    from .lib.file_storage import file_storage

    if not tender["href"]:
        return []
    try:
        resp = page.request.get(tender["href"], timeout=60000)
        body = resp.body() if resp.ok else b""
        if len(body) < 100 or not body.startswith(b"%PDF"):
            logger.info("GeM %s: no PDF (HTTP %s, %s bytes)", tender["reference_no"], resp.status, len(body))
            return []
        name = f"{tender['reference_no'].replace('/', '-')}.pdf"
        path = os.path.join(settings.TENDER_PARSING_TEMP_DIR or tempfile.gettempdir(), name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(body)
        try:
            s3 = file_storage.upload(path, reference_no=tender["reference_no"])
        finally:
            os.remove(path)
        return [{"type": "Tender Document", "name": name, "size_kb": str(round(len(body) / 1024)), "url": s3["url"]}]
    except Exception as e:  # a PDF is a bonus: never lose the tender for it
        logger.warning("GeM %s: PDF download failed: %s", tender["reference_no"], e)
        return []


def _first_bid(page) -> str | None:
    link = page.locator("a.bid_no_hover").first
    return link.inner_text().strip() if link.count() else None


def _wait_list(page, before: str | None = None) -> None:
    """Wait until the list shows bids (and, after a click, other bids than `before`) or says there are none."""
    deadline = time.monotonic() + PAGE_WAIT_MS / 1000
    while time.monotonic() < deadline:
        first = _first_bid(page)
        if first and first != before:
            return
        if "No data found" in page.locator("body").inner_text():
            return
        time.sleep(0.5)
    raise TimeoutError("GeM bid list did not load")


def _search(page, keyword: str) -> None:
    page.goto(LIST_URL, wait_until="networkidle", timeout=60000)
    page.locator("#searchBid").fill(keyword, timeout=20000)
    page.locator("#searchBidRA").click()
    _wait_list(page)
    before = _first_bid(page)
    sort = page.locator("#Bid-Start-Date-Latest")
    if sort.count():
        page.locator("#currentSort").click()
        sort.click()
        _wait_list(page, before)
        time.sleep(1)  # the list is drawn again once more after the sort


def _keyword(page, item: dict, dates: set[date], seen: set[str]) -> None:
    """Add every bid of this keyword that started in the window to item["tenders"]."""
    _search(page, item["keyword"])
    oldest = min(dates)
    for _ in range(MAX_PAGES):
        cards = page.evaluate(_CARDS_JS)
        for card in cards:
            d = start_date(card.get("start"))
            if d not in dates:
                item["out_of_range"] = item.get("out_of_range", 0) + 1
                continue
            if card["bid_no"] in seen or is_excluded(card.get("items") or ""):
                continue
            seen.add(card["bid_no"])
            tender = to_tender(card, item["category"], item["sub_category"], item["keyword"])
            tender["Tenders Documents"] = _download_pdf(page, tender)
            item["tenders"].append(tender)
        starts = [start_date(c.get("start")) for c in cards]
        if not cards or any(d and d < oldest for d in starts):
            return  # latest first: the rest of the list is older than the window
        nxt = page.locator("#light-pagination a.next")
        if not nxt.count():
            return
        before = _first_bid(page)
        nxt.click()
        _wait_list(page, before)


def scrape(headless: bool = True, days: int = 0, only_keyword: str | None = None) -> list[dict]:
    """One item per keyword: {portal, category, sub_category, keyword, tenders, error, out_of_range}.
    A keyword that fails is tried once more in a fresh tab."""
    from playwright.sync_api import sync_playwright

    from .lib.browser import detect_chrome_path

    dates = published_window(days)
    items = [{"portal": GEM_PORTAL, "category": c, "sub_category": s, "keyword": k, "tenders": [], "error": None}
             for c, subs in GEM_CATEGORY_CONFIG.items() for s, cfg in subs.items() for k in cfg["keywords"]
             if not only_keyword or k.lower() == only_keyword.lower()]
    seen: set[str] = set()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=os.environ.get("CHROME_PATH") or detect_chrome_path(), headless=headless,
            args=["--disable-blink-features=AutomationControlled", "--disable-features=ChromeWhatsNewUI"])
        try:
            for item in items:
                for attempt in (1, 2):
                    page = browser.new_page()
                    kept = {t["reference_no"] for t in item["tenders"]}
                    try:
                        _keyword(page, item, dates, seen)
                        item["error"] = None
                        break
                    except Exception as e:
                        item["error"] = f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"
                        logger.warning("GeM %s: %s (attempt %s)", item["keyword"], item["error"], attempt)
                        # bids read in the failed try stay; the retry only adds the ones it had not reached
                        seen.update(t["reference_no"] for t in item["tenders"] if t["reference_no"] not in kept)
                    finally:
                        page.close()
                logger.info("GeM %s > %s: %s tenders", item["sub_category"], item["keyword"], len(item["tenders"]))
        finally:
            browser.close()
    return items
