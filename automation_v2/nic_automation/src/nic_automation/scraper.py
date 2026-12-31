import base64
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright

from nic_automation.captcha_decoder import _model, fix_case, solve_candidates
from nic_automation.target_websites import CATEGORY_CONFIG, EXCLUSION_KEYWORDS, website


# per thread: ctx = the website being scraped ("wbtenders.gov.in"), problems = {tender id: why it has no files}
_local = threading.local()
_progress_lock = threading.Lock()
_progress_at = {}   # website -> time of its last progress line
ORGS_SEARCHED = {}  # portal -> organisations walked by org_scraper, for the summary


def log(msg: str) -> None:
    """`date time  website  msg` in one write, so parallel browsers cannot mix up a multi-line block."""
    parts = (f"{datetime.now():%Y-%m-%d %H:%M:%S}", getattr(_local, "ctx", ""), msg)
    sys.stdout.write("  ".join(p for p in parts if p) + "\n")
    sys.stdout.flush()


def _problem(tender_id: str, why: str) -> None:
    """Remember why a tender has no files; log_block shows it next to the tender instead of a separate line."""
    if not hasattr(_local, "problems"):
        _local.problems = {}
    _local.problems[tender_id] = why


def why_no_files(tender_id: str) -> str | None:
    return getattr(_local, "problems", {}).pop(tender_id, None)


def progress(text: str, every: int = 300) -> None:
    """At most one line per website every `every` seconds: shows the job is alive while nothing is found."""
    host, now = getattr(_local, "ctx", ""), time.monotonic()
    with _progress_lock:
        if now - _progress_at.setdefault(host, now) < every:
            return
        _progress_at[host] = now
    log(f"progress: {text}")


def log_block(where: str, tenders: list[dict], out_of_range: int = 0) -> None:
    """One block per keyword / organisation that found tenders: each tender with its files and links.
    `out_of_range`: tenders the website also listed, but e-Published outside the date window."""
    lines = [where, f"    {len(tenders)} tender{'' if len(tenders) == 1 else 's'} found"
                    + (f", {out_of_range} more out of date range" if out_of_range else "")]
    for t in tenders:
        ref, docs = t["reference_no"], t["Tenders Documents"]
        why = why_no_files(ref) or "no listed document was in the zip"
        lines.append(f"    {ref}   {len(docs)} file{'' if len(docs) == 1 else 's'}" if docs
                     else f"    {ref}   NO FILES ({why})")
        width = max((len(d["name"]) for d in docs), default=0)
        lines += [f"        {d['name']:<{width}}   {d['url']}" for d in docs]
    log("\n".join(lines) + "\n")


def log_summary(portal: str, keyword_items: list[dict], org_items: list[dict], window: str, minutes: float,
                crashed: list[str] = ()) -> None:
    """Per website: tenders found per category, one UNTITLED row for the organisation flow, then every error.
    "Out of range" = tenders the website listed for the keywords but e-Published outside the window; a tender
    listed under two keywords counts under both."""
    def counts(items):
        tenders = [t for i in items for t in i["tenders"]]
        return (len(tenders), sum(1 for t in tenders if t["Tenders Documents"]),
                sum(i.get("out_of_range", 0) for i in items))

    by_cat = {}
    for it in keyword_items:
        by_cat.setdefault(it["category"], []).append(it)
    rows = [(cat, f"{len(its)} kw", *counts(its)) for cat, its in by_cat.items()]
    orgs = ORGS_SEARCHED.get(portal)
    out_of_range = sum(r[4] for r in rows)
    # the organisation flow does not count its out-of-range tenders
    rows.append(("UNTITLED", "-" if orgs is None else f"{orgs} orgs", *counts(org_items)[:2], "-"))
    rows.append(("TOTAL", "", sum(r[2] for r in rows), sum(r[3] for r in rows), out_of_range))
    errors = [f"{i['category']} > {i['keyword']}: {i['error']}" for i in keyword_items if i["error"]]
    errors += [f"UNTITLED > {i['organisation'] or 'website'}: {i['error']}" for i in org_items if i["error"]]
    errors += list(crashed)
    w = max(len(r[0]) for r in rows) + 3
    lines = [f"SUMMARY  {window}  ({minutes:.1f} min)",
             f"    {'Category':<{w}}{'Searched':<10}{'Tenders':>8}{'With files':>13}{'Out of range':>15}"]
    lines += [f"    {c:<{w}}{s:<10}{t:>8}{f:>13}{o:>15}" for c, s, t, f, o in rows]
    if errors:
        lines += [f"    Errors: {len(errors)}"] + [f"        {e}" for e in errors]
    _local.ctx = urlparse(portal).netloc
    try:
        log("\n".join(lines) + "\n")
    finally:
        _local.ctx = ""


def is_excluded(text: str) -> bool:
    text = text.lower()
    return any(k.lower() in text for k in EXCLUSION_KEYWORDS)


IST = timezone(timedelta(hours=5, minutes=30))  # portal dates are India time; the container clock is UTC


def today_ist() -> date:
    return datetime.now(IST).date()


def published_window(days: int = 0, today: date | None = None) -> set[date]:
    """Today (IST) and the `days` days before it: the e-Published dates a run keeps."""
    today = today or today_ist()
    return {today - timedelta(days=d) for d in range(days + 1)}


def window_label(dates: set[date]) -> str:
    lo, hi = min(dates), max(dates)
    return f"{hi:%d-%b-%Y}" if lo == hi else f"{lo:%d-%b-%Y} .. {hi:%d-%b-%Y}"


def published_date(text: str) -> date | None:
    """Date part of an e-Published Date cell like "10-Nov-2026 02:15 PM"; None if it can't be read."""
    try:
        return datetime.strptime((text or "").split()[0], "%d-%b-%Y").date()
    except (ValueError, IndexError):
        return None


def published_col(page) -> int:
    """Index of the "e-Published Date" column, from the list header (S.No, e-Published Date, ... is the norm)."""
    headers = page.locator("#table tr.list_header td").all_inner_texts()
    return next((i for i, h in enumerate(headers) if "published" in h.lower()), 1)


def parse_results(page):
    """Rows of the result table: detail link, the tender id shown in the list and its e-Published date."""
    rows = []
    col = published_col(page)
    for tr in page.locator("#table tr.even, #table tr.odd").all():
        link = tr.locator("a[title='View Tender Information']")
        tds = tr.locator("td")
        cell = tds.nth(4).inner_text().replace(link.inner_text(), "")
        refs = re.findall(r"\[([^\]]*)\]", cell)  # [ref no][tender id]
        rows.append({"id": refs[-1] if refs else link.get_attribute("href"),
                     "href": urljoin(page.url, link.get_attribute("href")),
                     "published": published_date(tds.nth(col).inner_text()) if tds.count() > col else None})
    return rows


assert published_date("10-Nov-2026 02:15 PM") == date(2026, 11, 10)
assert published_date(" 06-Nov-2026 05:15 PM ") == date(2026, 11, 6)
assert published_date("") is None and published_date("NA") is None
assert published_window(2, date(2026, 11, 12)) == {date(2026, 11, 12), date(2026, 11, 11), date(2026, 11, 10)}
assert published_window(0, date(2026, 11, 12)) == {date(2026, 11, 12)}
assert window_label(published_window(2, date(2026, 11, 12))) == "10-Nov-2026 .. 12-Nov-2026"


# every "label | value" pair of the page, keyed by the page's own label; nested tables (documents) are skipped
PAGE_FIELDS_JS = """() => {
    const clean = t => t.replace(/ /g, ' ').trim();
    const out = {};
    for (const td of document.querySelectorAll('td.td_caption')) {
        const label = clean(td.innerText), val = td.nextElementSibling;
        if (!label || !val || val.querySelector('table') || val.classList.contains('td_caption') || label in out) continue;
        out[label] = clean(val.innerText);
    }
    return out;
}"""
REQUIRED = ["Tender ID", "Work Description", "EMD Amount in ₹"]


# wbtenders lists all of an org's tenders on one page (723 rows seen); this only matters if a portal pages them
NEXT_PAGE = 'a#linkFwd, a:text-is("Next >")'
MAX_PAGES = 1000  # guard against a pager that never ends
ZIP_LINK = 'a:has-text("Download as zip file")'
DOWNLOAD_DIR = Path(__file__).parent / "downloads"
CAPTCHA_TEXT = "#captchaText"
CAPTCHA_IMG = "#captchaImage"
CAPTCHA_REFRESH = "#captcha"
CAPTCHA_SUBMIT = "#Submit"
CAPTCHA_TRIES = 10
BROWSERS = 1  # sub-categories searched at once, one browser each: 2 sync workers x 7 browsers crashed Docker
CHROMIUM_ARGS = ["--disable-dev-shm-usage",  # Docker gives /dev/shm only 64 MB
                 "--disable-gpu", "--disable-extensions",
                 "--disable-features=BackForwardCache,Translate,MediaRouter",  # don't keep the pages already left
                 "--js-flags=--max-old-space-size=256"]


def _captcha_image(tab):
    """The captcha bytes and their src (used to tell a refreshed image)."""
    src = tab.locator(CAPTCHA_IMG).get_attribute("src") or ""
    if src.startswith("data:"):
        return base64.b64decode(src.split(",", 1)[1]), src
    return tab.locator(CAPTCHA_IMG).screenshot(), src


def _refresh_captcha(tab, old_src):
    tab.click(CAPTCHA_REFRESH)
    for _ in range(20):
        tab.wait_for_timeout(250)
        if (tab.locator(CAPTCHA_IMG).get_attribute("src") or "") != old_src:
            return


def _auto_captcha(tab, tender_id, tries=CAPTCHA_TRIES):
    """Fill the DocDownCaptcha form; success returns to the details page with an sp= zip link."""
    try:
        tab.locator(CAPTCHA_IMG).wait_for(timeout=20_000)
    except PlaywrightTimeoutError:
        return False
    submitted = 0
    for _ in range(tries * 3):  # refreshes for unreadable images don't count as tries
        if submitted >= tries:
            break
        image, src = _captcha_image(tab)
        text = next((t for t in solve_candidates(image) if len(t) == 6), None)
        if text is None:
            _refresh_captcha(tab, src)
            continue
        text = str(fix_case(text, image))
        submitted += 1
        tab.fill(CAPTCHA_TEXT, text)
        tab.click(CAPTCHA_SUBMIT)
        tab.wait_for_load_state()
        if tab.locator(f'{ZIP_LINK}[href*="sp="]').count():
            return True
        if not tab.locator(CAPTCHA_TEXT).count():
            return False
    return False


def download_zip(tab, tender_id):
    """Without sp= the link leads to a captcha; once solved (or already solved this session) it has sp= and downloads."""
    link = tab.locator(ZIP_LINK).first
    try:
        link.wait_for(timeout=15_000)
    except PlaywrightTimeoutError:
        _problem(tender_id, "no zip link on the page")
        return None
    if "sp=" not in (link.get_attribute("href") or ""):
        link.click()
        if not _auto_captcha(tab, tender_id):
            _problem(tender_id, "captcha not solved")
            return None
    link = tab.locator(f'{ZIP_LINK}[href*="sp="]').first
    with tab.expect_download() as dl:
        link.click()
    DOWNLOAD_DIR.mkdir(exist_ok=True)
    path = DOWNLOAD_DIR / f"{tender_id}.zip"
    dl.value.save_as(path)
    dl.value.delete()  # the browser's own copy; otherwise every zip stays until the browser closes
    return str(path)


def tender_details(context, href, tender_id):
    """Open the tender in its own tab; returns the page's label/value dict, or None if excluded."""
    tab = context.new_page()
    try:
        tab.goto(href)
        tab.wait_for_load_state()
        tab.wait_for_selector("text=Work Description")
        details = tab.evaluate(PAGE_FIELDS_JS)
        # Download links are not public on this page, so only name/size are captured.
        docs = []
        for sel, name_i, size_i, kind in (
            ("#table tr:has(td.td_field)", 1, 3, "NIT"),
            ("#workItemDocumenttable tr:has(td:nth-child(5))", 2, 4, None),
        ):
            for tr in tab.locator(sel).all():
                tds = tr.locator("td")
                if tds.count() > size_i and tds.first.inner_text().strip().isdigit():
                    docs.append({
                        "type": kind or tds.nth(1).inner_text().strip(),
                        "name": tds.nth(name_i).inner_text().strip(),
                        "size_kb": tds.nth(size_i).inner_text().strip(),
                    })
        details["Tenders Documents"] = docs
        missing = [k for k in REQUIRED if not details.get(k)]
        if missing:
            log(f"WARNING {tender_id}: page missing {missing}")
        if is_excluded(details.get("Work Description", "")):
            return None
        details["zip_path"] = download_zip(tab, details.get("Tender ID") or tender_id)
        return details
    finally:
        tab.close()


# ---- New portal format (wbtenders.gov.in, etender.up.nic.in): one page that never reloads. A tender has no
# link of its own, so it is opened by clicking its row, read, and left with the page's Back button. ----
V2_LIST = "/#/ActiveTenders"
V2_CAPTCHA = 'img[alt="Captcha image"]'
V2_NEXT = "#pagination button >> nth=2"  # first, previous, next, last
V2_TIMEOUT = 150_000  # ms; the site answers in 1-2 s, but at times holds every answer back for about 30 s
# ms, for a click: the element is already there, and a click that waits is one a captcha box lies over
V2_CLICK = 15_000
V2_CAPTCHA_TRIES = 20  # the reader is right about 1 time in 4 here (8 of 31 measured); a wrong try costs half a second
# the image at its real size (it is shown scaled down, and asking the server for it again gives a new captcha)
V2_IMAGE_JS = """e => { const c = document.createElement('canvas'); c.width = e.naturalWidth; c.height = e.naturalHeight;
    c.getContext('2d').drawImage(e, 0, 0); return c.toDataURL('image/png'); }"""
# same output as PAGE_FIELDS_JS + the documents loop of tender_details, for the new page
V2_FIELDS_JS = r"""() => {
    const clean = t => (t || '').replace(/ /g, ' ').trim();
    const fields = {}, docs = [];
    const put = (label, value) => {
        label = clean(label).replace(/\s+/g, ' ').replace(/\s*:$/, '');
        if (label && !(label in fields)) fields[label] = clean(value);
    };
    for (const s of document.querySelectorAll('span.text-tertiary.font-weight-bold')) {  // top block: "Tender ID :" | value
        const col = s.closest('.v-col');
        if (col && col.nextElementSibling && clean(s.innerText).endsWith(':')) put(s.innerText, col.nextElementSibling.innerText);
    }
    for (const td of document.querySelectorAll('td.bg-grey-lighten-4')) {  // sections: label cell | value cell
        const val = td.nextElementSibling;
        if (val && !val.classList.contains('bg-grey-lighten-4') && !val.querySelector('table')) put(td.innerText, val.innerText);
    }
    for (const table of document.querySelectorAll('table')) {  // NIT Document and Work Item Documents
        const heads = [...table.querySelectorAll('thead th')].map(th => clean(th.innerText));
        const name = heads.indexOf('Document Name'), type = heads.indexOf('Document Type');
        const size = heads.findIndex(h => h.startsWith('Document Size'));
        if (name < 0 || size < 0) continue;
        for (const tr of table.querySelectorAll('tbody tr')) {
            const td = tr.children;
            if (td.length > Math.max(name, size))
                docs.push({type: type < 0 ? 'NIT' : clean(td[type].innerText), name: clean(td[name].innerText),
                           size_kb: clean(td[size].innerText)});
        }
    }
    return {fields, docs};
}"""


# the three lists: tenders of a keyword, the organisations, tenders of one organisation
V2_LISTS = ("activesearch/active-tender-list", "rightmenu/tenders-organisation-list",
            "rightmenu/tender-list-by-organisation")


def _v2_is_list(response) -> bool:
    return any(name in response.url for name in V2_LISTS)


def _v2_rows(resp) -> list[dict]:
    """The rows of any of the three list answers."""
    data = resp.json()
    return data if isinstance(data, list) else data.get("tenderDetailListDto") or data.get("tenderOrganisationDTO") or []


def _v2_captcha(box, stale=None):
    """(text, image src) of the captcha inside `box` (the page or the download box). Waits for an image other
    than `stale` (a wrong answer makes the site load a new one) and refreshes images it cannot read."""
    img = box.locator(V2_CAPTCHA).first
    src = stale
    for _ in range(CAPTCHA_TRIES * 3):
        loaded = False
        for _ in range(40):
            src = img.get_attribute("src")
            loaded = img.evaluate("e => e.complete && e.naturalWidth > 0")
            if src != stale and loaded:
                break
            img.page.wait_for_timeout(250)
        if loaded:  # an image that did not load is refreshed like one that can't be read
            data = base64.b64decode(img.evaluate(V2_IMAGE_JS).split(",", 1)[1])
            # letters and digits only: the site's box drops any other character, then refuses to send the form
            text = next((t for t in solve_candidates(data) if len(t) == 6 and t.isascii() and t.isalnum()), None)
            if text:
                return str(fix_case(text, data)), src
        stale = src
        box.locator('img[src*="refresh"]').first.click(timeout=V2_CLICK)
    return None, src


def _v2_box(page):
    """The captcha box the site opens over the page (zip download, or "Maximum limit reached")."""
    return page.locator(".v-overlay__content").filter(has=page.locator(V2_CAPTCHA))


def _v2_answer(page, click):
    """Do a click that loads the list and return the server's answer. None when the page sent nothing: it
    ignores the click while it is still loading, and when its own check of the form fails."""
    try:
        with page.expect_request(_v2_is_list, timeout=10_000) as req:
            click()
    except PlaywrightTimeoutError:
        return None
    return req.value.response()  # however long the site takes; None if the connection broke


def _v2_load_list(page, click, box_first=False):
    """`click` loads a page of a list; returns its rows. One solved captcha covers 5 loads: the site refuses
    the next one and asks for a captcha in a box, and the right answer loads the page that was asked for.
    `box_first`: this click always opens the box before anything is sent (an organisation's tender count)."""
    resp = None
    if box_first:
        click()
    else:
        resp = _v2_answer(page, click)
        if resp is None:
            raise RuntimeError("the list did not load")
    box, src, tries = _v2_box(page), None, 0
    while resp is None or not resp.ok:
        text, src = _v2_captcha(box, src)
        if not text or tries == V2_CAPTCHA_TRIES:
            raise RuntimeError("list captcha not solved")
        tries += 1
        box.locator("#captcha").fill(text)
        resp = _v2_answer(page, lambda: box.get_by_role("button", name="Submit").click(timeout=V2_CLICK))
    return _v2_rows(resp)


def _v2_search(page, keyword=None, field="#txt_tenderTitle"):
    """Type the keyword into `field` (none on the organisations page; "#txt_tenderId" for one tender) and the
    captcha, press Search. Returns (rows of the first page, how many the site lists in all). The rows are the
    site's own data: {"tenderId", "publishDate", ...}."""
    src = None
    for attempt in range(V2_CAPTCHA_TRIES):
        if keyword is not None:
            page.fill(field, keyword)  # on every try: the page empties the form when it finishes loading
        if keyword is not None and not attempt:
            page.wait_for_timeout(500)
            refused = page.locator(f"{field}-messages").inner_text().strip()
            if refused:  # the site's own rule: 3+ letters, only a few special characters
                raise RuntimeError(f"the website does not accept this keyword: {refused}")
        text, src = _v2_captcha(page, src)
        if not text:
            break
        page.fill("#captcha", text)
        resp = _v2_answer(page, lambda: page.click("#btn_Search", timeout=V2_CLICK))
        if resp is None:  # nothing was sent, so the image did not change: get a new one instead of the same read
            page.locator('img[src*="refresh"]').first.click(timeout=V2_CLICK)
        elif resp.ok:
            return _v2_rows(resp), int(resp.json().get("tendersCount") or 0)
    raise RuntimeError("search captcha not solved")


def _v2_zip(page, tender_id):
    """"Download as zip file" opens a captcha box; the right answer starts the download. Every zip needs its own."""
    link = page.locator(ZIP_LINK).first
    if not link.count():
        _problem(tender_id, "no zip link on the page")
        return None
    link.click(timeout=V2_CLICK)
    box, src = _v2_box(page), None
    try:
        for _ in range(V2_CAPTCHA_TRIES):
            text, src = _v2_captcha(box, src)
            if not text:
                break
            box.locator("#captcha").fill(text)
            try:
                with page.expect_download(timeout=120_000) as dl:
                    with page.expect_response(lambda r: "downloadZipDocuments/validate" in r.url) as resp:
                        box.get_by_role("button", name="Submit").click(timeout=V2_CLICK)
                    if not resp.value.ok:
                        raise ValueError("wrong captcha")  # leaves expect_download without waiting for a file
            except (ValueError, PlaywrightTimeoutError):
                continue
            DOWNLOAD_DIR.mkdir(exist_ok=True)
            path = DOWNLOAD_DIR / f"{tender_id}.zip"
            dl.value.save_as(path)
            dl.value.delete()  # the browser's own copy
            return str(path)
        _problem(tender_id, "captcha not solved")
        return None
    finally:
        if box.count() and box.first.is_visible():
            box.locator("button.dialog-close").click(timeout=V2_CLICK)


# rows the new page leaves out when their value is "Nil" (the old page always showed them): label -> where the
# site's own data for the tender (home/tender-info-details, loaded when the tender opens) holds the value
V2_HIDDEN_FIELDS = {"Fee Payable To": ("tenderFeeDetails", "feePayableTo"),
                    "Fee Payable At": ("tenderFeeDetails", "feePayableAt"),
                    "EMD Payable To": ("emdfeeDetails", "emdPayableTo"),
                    "EMD Payable At": ("emdfeeDetails", "emdPayableAt")}


def _v2_add_hidden(fields: dict, info: dict) -> None:
    """Add the V2_HIDDEN_FIELDS the page did not show, from the site's data; a value shown on the page wins."""
    other = info.get("tenderOtherInfo") or {}
    for label, (group, key) in V2_HIDDEN_FIELDS.items():
        value = (other.get(group) or {}).get(key)
        if value is not None:
            fields.setdefault(label, str(value))


_fields = {"EMD Payable To": "WBPDCL"}
_v2_add_hidden(_fields, {"tenderOtherInfo": {"emdfeeDetails": {"emdPayableTo": "Nil", "emdPayableAt": "Nil"},
                                             "tenderFeeDetails": {"feePayableTo": None}}})
assert _fields == {"EMD Payable To": "WBPDCL", "EMD Payable At": "Nil"}  # page wins; hidden one filled; None: no key
_v2_add_hidden(_fields, {})  # no data at all: nothing changes
assert len(_fields) == 2


def _v2_details(page, tender_id):
    """Open the tender from its row of the list, read the page, download the zip, go back to the list.
    Returns (the page's label/value dict, or None if excluded; the rows of the list as Back loaded them)."""
    info = {}

    def keep(resp):  # the site's own data for the tender, sent while the page opens
        if resp.url.endswith("home/tender-info-details") and resp.ok:
            try:
                info.update(resp.json())
            except Exception:  # unreadable: the page's fields are still taken
                pass

    page.on("response", keep)
    try:
        row = page.locator("table tbody tr", has_text=f"[{tender_id}]").first
        row.locator('i[aria-label="View Button"]').click(timeout=V2_CLICK)
        page.wait_for_selector("#element-to-print")
        details = None
        try:
            page.click("#element-to-print", timeout=V2_CLICK)  # Expand All: a section is not in the page until opened
            page.locator("td.bg-grey-lighten-4", has_text="Work Description").first.wait_for()
            data = page.evaluate(V2_FIELDS_JS)
            _v2_add_hidden(data["fields"], info)
            details = {**data["fields"], "Tenders Documents": data["docs"]}
            missing = [k for k in REQUIRED if not details.get(k)]
            if missing:
                log(f"WARNING {tender_id}: page missing {missing}")
            if is_excluded(details.get("Work Description", "")):
                details = None
            else:
                details["zip_path"] = _v2_zip(page, details.get("Tender ID") or tender_id)
        finally:
            back = page.get_by_role("button", name="Back", exact=True)
            rows = _v2_load_list(page, lambda: back.click(timeout=V2_CLICK))
    finally:
        page.remove_listener("response", keep)
    return details, rows


def _v2_done(days: list, dates: set[date]) -> bool:
    """The list is newest first: when a page ends before the window, the pages after it hold nothing we keep.
    If the page is not in that order (or a date can't be read), say no and read on."""
    return bool(days) and None not in days and days == sorted(days, reverse=True) and days[-1] < min(dates)


assert _v2_done([date(2026, 12, 7), date(2026, 12, 5)], {date(2026, 12, 7), date(2026, 12, 6)})
assert not _v2_done([date(2026, 12, 7), date(2026, 12, 6)], {date(2026, 12, 7), date(2026, 12, 6)})  # may go on
assert not _v2_done([date(2026, 12, 1), date(2026, 12, 5)], {date(2026, 12, 7)})  # not newest first
assert not _v2_done([], {date(2026, 12, 7)}) and not _v2_done([None], {date(2026, 12, 7)})


def _v2_walk(page, rows, dates, total: int, claim, on_rows=lambda rows: None):
    """Open one by one every tender of the open list (`rows` = its first page) that `claim(row)` takes, and
    yield (row, details). Back loads the page again after each tender and tenders published in the same minute
    can change places, so the next one is always picked from the rows as they are now. `claim` must refuse a
    tender it took before. `on_rows(rows)` sees every page as loaded. Ends at the last page (`total` rows read,
    or no Next) or after the page that ends before the date window."""
    read = 0
    for _ in range(MAX_PAGES):
        on_rows(rows)
        while (row := next((r for r in rows if claim(r)), None)) is not None:
            details, rows = _v2_details(page, row["tenderId"])
            on_rows(rows)
            yield row, details
        read += len(rows)
        if not rows or (total and read >= total) or _v2_done([published_date(r["publishDate"]) for r in rows], dates):
            return
        nxt = page.locator(V2_NEXT)
        try:
            nxt.wait_for(timeout=15_000)
        except PlaywrightTimeoutError:  # a list that fits on one page has no pager at all
            return
        if nxt.is_disabled():
            return
        rows = _v2_load_list(page, lambda: nxt.click(timeout=V2_CLICK))


def _v2_open_list(page, list_url) -> None:
    """Open the search page (#/ActiveTenders) and wait until a Search can be pressed."""
    page.set_default_timeout(V2_TIMEOUT)
    page.goto(list_url)
    page.wait_for_selector("#txt_tenderTitle")
    page.wait_for_load_state("networkidle")  # a Search pressed while the page still loads is ignored


def _v2_keyword(context, list_url, item, seen, seen_lock, dates) -> None:
    """New-format portal: search the keyword and add every tender e-Published in the window to item["tenders"].
    Each try runs in a new tab, closed after it: memory stays flat over a long run, and a captcha box left open
    by a failure is gone. A failed try frees the tender it was opening, and the keyword is searched once more."""
    listed, in_range, opening, total = set(), set(), [], 0  # tender ids; the one being opened; the site's count

    def count(rows):
        listed.update(r["tenderId"] for r in rows)
        in_range.update(r["tenderId"] for r in rows if published_date(r["publishDate"]) in dates)
        item["out_of_range"] = max(total, len(listed)) - len(in_range)  # the site's total; the rows read if none

    def claim(r):
        with seen_lock:  # shared across sub-categories: a tender found twice is opened once
            if published_date(r["publishDate"]) not in dates or r["tenderId"] in seen:
                return False
            seen.add(r["tenderId"])
            opening[:] = [r["tenderId"]]
            return True

    for attempt in (1, 2):
        page = context.new_page()
        try:
            _v2_open_list(page, list_url)
            rows, total = _v2_search(page, item["keyword"])
            for r, details in _v2_walk(page, rows, dates, total, claim, count):
                opening.clear()
                if details is not None:
                    item["tenders"].append({"category": item["category"], "sub_category": item["sub_category"],
                                            "keyword": item["keyword"], "href": None, "id": r["tenderId"],
                                            **details})
            return
        except Exception as e:
            with seen_lock:
                seen.difference_update(opening)  # not read: free for the next try or another keyword
            opening.clear()
            if attempt == 2 or "does not accept" in str(e):
                raise
            log(f"ERROR {item['category']} > {item['keyword']}: {type(e).__name__}: "
                f"{str(e).splitlines()[0] if str(e) else ''} ({len(item['tenders'])} tenders kept, trying once more)")
        finally:
            page.close()


def _use_v2_lib():
    """automation_v2.lib helpers read django.conf.settings (lazy, no django.setup()/apps/DB needed)."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")


def _finish(tender, extract_and_upload) -> None:
    """Upload the tender's zip to S3; keep only the documents that came from it, each with its url."""
    reference_no = tender.get("Tender ID") or tender["id"]
    tender["reference_no"] = reference_no
    zip_path = tender.pop("zip_path")
    s3_list = []
    if zip_path:
        try:
            s3_list = extract_and_upload(zip_path, reference_no)
        except Exception as e:
            _problem(reference_no, f"upload failed: {e}")
    urls = {x["key"].rsplit("/", 1)[-1]: x["url"] for x in s3_list}  # file name -> link
    for doc in tender["Tenders Documents"]:
        doc["url"] = urls.get(doc["name"])
    # only documents that came from the zip and are on S3; the rest (e.g. the NIT) are dropped
    tender["Tenders Documents"] = [d for d in tender["Tenders Documents"] if d["url"]]
    tender.pop("href", None)
    tender.pop("id", None)


def _late(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() > deadline


def _scrape_group(portal, group, seen, seen_lock, headless, extract_and_upload, finish, dates, deadline=None) -> None:
    """One sub-category's keywords on one portal, in this thread's own browser (Playwright objects are per thread).
    Past `deadline` the keywords not started are marked `left` and nothing more is searched.
    Fills each item of `group` in place; a browser crash marks the unfinished items failed instead of raising."""
    host = urlparse(portal).netloc
    label = f"{group[0]['category']}/{group[0]['sub_category']}"
    if _late(deadline):
        for item in group:
            item["left"] = True
        return
    _local.ctx = host
    done = 0
    try:
        chrome = os.environ.get("CHROME_PATH")  # the Docker image ships /usr/bin/chromium, not Playwright's build
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=headless, args=CHROMIUM_ARGS,
                                        executable_path=chrome if chrome and os.path.exists(chrome) else None)
            context = browser.new_context()
            page = context.new_page()
            try:  # one check per group, so a dead portal doesn't cost a timeout per keyword
                page.goto(urljoin(portal, "/"))  # the site itself: an old ".../nicgep/app" address is now the login page
                page.wait_for_selector("#SearchDescription, #app", state="attached", timeout=30_000)
                new_ui = not page.locator("#SearchDescription").count()  # the new format is an empty page with #app
                list_url = urljoin(portal, V2_LIST)
                if new_ui:
                    _v2_open_list(page, list_url)
                    page.close()  # each keyword opens its own tab
            except Exception as e:
                log(f"ERROR {label}: portal skipped: {type(e).__name__}: {str(e).splitlines()[0]}")
                for item in group:
                    item["error"] = f"portal unreachable / not a NIC search page: {type(e).__name__}"
                    finish(item)
                done = len(group)
                return
            any_zip = False  # once one captcha passed, the session carries sp= and later zips download without a captcha
            for ki, item in enumerate(group, 1):
                if ki > 1 and _late(deadline):
                    for rest in group[ki - 1:]:
                        rest["left"] = True
                    done = len(group)
                    break
                keyword = item["keyword"]
                where = f"{item['category']} > {keyword}"
                try:
                    if new_ui:
                        _v2_keyword(context, list_url, item, seen, seen_lock, dates)
                    else:
                        page.goto(portal)
                        page.fill("#SearchDescription", keyword)
                        page.press("#SearchDescription", "Enter")
                        page.wait_for_load_state()
                        if page.locator("#table").count() == 0:
                            if not page.get_by_text("No Tenders found").count():
                                item["error"] = "no result table and no 'No Tenders found' message (search captcha?)"
                                log(f"ERROR {where}: {item['error']}")
                            finish(item)
                            done = ki
                            continue
                        rows, pages = parse_results(page), 1
                        while pages < MAX_PAGES and page.locator(NEXT_PAGE).count():  # same paging as the organisation flow
                            page.locator(NEXT_PAGE).first.click()
                            page.wait_for_load_state()
                            known = {r["id"] for r in rows}
                            more = [r for r in parse_results(page) if r["id"] not in known]
                            if not more:  # a pager that still shows Next on its last page
                                break
                            rows += more
                            pages += 1
                        fresh = [r for r in rows if r["published"] in dates]  # only tenders e-Published in the window
                        item["out_of_range"] = len(rows) - len(fresh)
                        with seen_lock:  # shared across sub-categories: a tender found twice is opened once
                            new = [r for r in fresh if r["id"] not in seen]
                            seen.update(r["id"] for r in new)
                        for row in new:
                            details = tender_details(context, row["href"], row["id"])
                            if details is None:
                                continue
                            any_zip = any_zip or bool(details["zip_path"])
                            item["tenders"].append({"category": item["category"], "sub_category": item["sub_category"],
                                                    "keyword": keyword, "href": row["href"], "id": row["id"], **details})
                except Exception as e:  # keep tenders already collected; move on to the next keyword
                    item["error"] = f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"
                    log(f"ERROR {where}: {item['error']} ({len(item['tenders'])} tenders kept)")
                failed = [t for t in item["tenders"] if not t["zip_path"]]
                if failed and any_zip:
                    for tender in failed:
                        try:
                            details = tender_details(context, tender["href"], tender.get("Tender ID") or tender["id"])
                            if details:
                                tender["zip_path"] = details["zip_path"]
                        except Exception as e:
                            _problem(tender.get("Tender ID") or tender["id"], f"retry failed: {type(e).__name__}")
                for tender in item["tenders"]:
                    _finish(tender, extract_and_upload)
                if item["tenders"]:
                    log_block(where, item["tenders"], item.get("out_of_range", 0))
                finish(item)
                done = ki
            browser.close()
    except Exception as e:  # browser crash: the other sub-categories keep going
        err = f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"
        log(f"ERROR {label}: browser crashed, {len(group) - done} keyword(s) not searched: {err}")
        for item in group[done:]:
            item["error"] = item["error"] or f"browser crashed: {err}"
            finish(item)
    finally:
        _local.ctx = ""


def scrape(portals: list[str], only_keyword: str | None = None, headless: bool = False,
           on_keyword=None, days: int = 0, only=None, deadline: float | None = None) -> list[dict]:
    """One item per (portal, keyword) searched: {portal, category, sub_category, keyword, tenders, error}.
    Per portal, every sub-category runs at the same time in its own browser; portals run one after another.
    `only`: just these (category, sub_category, keyword). `deadline` (time.monotonic()): once past it, the keywords not
    started come back with "left": True and were not searched.
    `on_keyword(item)` is called (from a worker thread) as soon as each keyword is finished (uploads done).
    A tender whose document captcha failed is still in `tenders`; its "Tenders Documents" is just empty
    (that list only holds files from the downloaded zip, each with its S3 url)."""
    _use_v2_lib()
    from automation_v2.lib.zip_utils import extract_and_upload
    _model()  # load the OCR model once here, not racing in every thread
    seen, seen_lock = set(), threading.Lock()
    items = []
    keywords = [(category, sub, keyword) for category, subs in CATEGORY_CONFIG.items()
                for sub, cfg in subs.items() for keyword in cfg["keywords"]
                if not only_keyword or keyword.lower() == only_keyword.lower()]
    if only is not None:
        wanted = {tuple(k) for k in only}
        keywords = [k for k in keywords if k in wanted]
    dates = published_window(days)  # today, plus `days` older days when the job asks for them

    def finish(item) -> None:
        with seen_lock:
            stats[0] += 1
            stats[1] += len(item["tenders"])
        progress(f"{stats[0]}/{len(keywords)} keywords, {stats[1]} tenders")
        if on_keyword:
            on_keyword(item)

    for portal in portals:
        stats = [0, 0]  # keywords finished, tenders found on this portal
        portal_items = [{"portal": portal, "category": c, "sub_category": s, "keyword": k,
                         "tenders": [], "error": None} for c, s, k in keywords]
        items += portal_items
        groups = {}
        for item in portal_items:
            groups.setdefault((item["category"], item["sub_category"]), []).append(item)
        with ThreadPoolExecutor(max_workers=max(min(len(groups), BROWSERS), 1)) as pool:
            futures = [pool.submit(_scrape_group, portal, g, seen, seen_lock, headless, extract_and_upload, finish,
                                   dates, deadline) for g in groups.values()]
            for f in futures:
                f.result()
    return items


def run(only_keyword: str | None = None) -> None:
    """Manual run: `python -m nic_automation [keyword]` prints each keyword's array as soon as it's done."""
    only_keyword = only_keyword or (sys.argv[1] if len(sys.argv) > 1 else None)
    sys.stdout.reconfigure(errors="replace")  # page fields contain ₹, which crashes a cp1252 console

    def show(item):
        if item["tenders"]:
            print(json.dumps(item["tenders"], ensure_ascii=False, indent=2), flush=True)

    started = time.monotonic()
    items = scrape(website, only_keyword, on_keyword=show)
    for portal in website:
        log_summary(portal, [i for i in items if i["portal"] == portal], [], window_label(published_window()),
                    (time.monotonic() - started) / 60)
