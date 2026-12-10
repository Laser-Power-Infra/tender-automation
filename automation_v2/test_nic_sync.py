"""nic_sync self-check. No browser, no DB, no network: scrape and emit are stubbed.

Run: uv run python -m automation_v2.test_nic_sync
"""
import os

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from automation_v2 import dispatch, nic_sync  # noqa: E402
from automation_v2.events import WEBHOOK_EVENTS  # noqa: E402
from automation_v2.schemas import sync_adapter  # noqa: E402

P = "https://etender.up.nic.in"
sent = []

assert "nic.synced_success" in WEBHOOK_EVENTS and "nic.synced_failed" in WEBHOOK_EVENTS

# one event per keyword, sent only after scrape() returned (browser closed, like fetch.py / sync_result.py)
tender = {"Tender ID": "2026_X_1", "Tenders Documents": [{"name": "BOQ.xls", "url": "https://s3/x"}]}
ITEMS = [
    {"portal": P, "category": "Manufacturing", "sub_category": "Cables", "keyword": "Cable", "tenders": [tender], "error": None},
    {"portal": P, "category": "EPC", "sub_category": "Solar", "keyword": "Solar PV", "tenders": [],
     "error": "no result table (search captcha?)"},
]
scraping = False


def emit(cid, event, data):
    assert not scraping, "webhook sent while the browser is open (Django refuses DB queries there)"
    sent.append((cid, event, data))


dispatch.emit = emit


days_seen = []  # (flow, days) each scrape was given


def fake_scrape(portals, headless, days):
    global scraping
    days_seen.append(("keywords", days))
    scraping = True
    try:
        if portals == ["https://dead.example.in"]:
            raise RuntimeError("browser died")
        return [dict(it, portal=portals[0]) for it in ITEMS]
    finally:
        scraping = False


untitled = {"Tender ID": "2026_X_9", "organisation": "Agra Development Authority", "keyword": None,
            "Tenders Documents": [{"name": "NIT.pdf", "url": "https://s3/y"}]}
flows = []


def fake_untitled(portal, headless, days):
    global scraping
    flows.append(("org", portal))
    days_seen.append(("org", days))
    scraping = True
    try:
        if portal == "https://dead.example.in":
            raise RuntimeError("org page died")
        return [{"portal": portal, "organisation": "Agra Development Authority", "tenders": [untitled], "error": None}]
    finally:
        scraping = False


nic_sync.scrape = fake_scrape
nic_sync.scrape_untitled = fake_untitled
nic_sync.run("whk_test", [P])
# keyword events first, then one event per organisation with untitled tenders
assert [e for _, e, _ in sent] == ["nic.synced_success", "nic.synced_failed", "nic.synced_success"], sent
assert sent[0] == ("whk_test", "nic.synced_success", {"type": "NIC_SYNC", "portal": P, "result": [tender], "error": None})
assert sent[1][2] == {"type": "NIC_SYNC", "portal": P, "result": [], "error": "no result table (search captcha?)"}
assert sent[2][2] == {"type": "NIC_SYNC", "portal": P, "result": [untitled], "error": None}

# one portal crashing: one failed event per crashed flow, and the next portal still runs both flows
sent.clear()
nic_sync.run("whk_test", ["https://dead.example.in", P])
assert [e for _, e, _ in sent] == ["nic.synced_failed", "nic.synced_failed",
                                   "nic.synced_success", "nic.synced_failed", "nic.synced_success"], sent
assert sent[0][2] == {"type": "NIC_SYNC", "portal": "https://dead.example.in", "result": None,
                      "error": "RuntimeError: browser died"}
assert sent[1][2]["error"] == "RuntimeError: org page died"

# days: default 0 (today only), and a job's days reach both flows
assert days_seen and all(d == 0 for _, d in days_seen), days_seen
days_seen.clear()
nic_sync.run("whk_test", [P], 2)
assert days_seen == [("keywords", 2), ("org", 2)], days_seen

# payload validation
assert sync_adapter.validate_python({"client_id": "whk_x", "portals": [P]}).portals == [P]
assert sync_adapter.validate_python({"portals": [P]}).days == 0
assert sync_adapter.validate_python({"portals": [P], "days": 2}).days == 2
for bad in ({"portals": []}, {"portals": ["etender.up.nic.in"]}, {}, {"portals": [P], "days": -1}):
    try:
        sync_adapter.validate_python(bad)
        raise AssertionError(f"should reject {bad}")
    except ValueError:
        pass

# log layout: one block per search that found tenders, then the per-website table by category
import contextlib  # noqa: E402
import io  # noqa: E402
import re  # noqa: E402

from nic_automation.scraper import log_block, log_summary  # noqa: E402  (nic_sync put its folder on sys.path)

ITEMS[0]["out_of_range"] = 4  # listed by the website, but e-Published outside the window
out = io.StringIO()
with contextlib.redirect_stdout(out):
    log_block("EPC > Cable", [
        {"reference_no": "2026_X_1", "Tenders Documents": [{"name": "BOQ.xls", "url": "https://s3/x"}]},
        {"reference_no": "2026_X_2", "Tenders Documents": []}], 8)
    log_block("EPC > Solar PV", [{"reference_no": "2026_X_3", "Tenders Documents": []}])
    log_summary(P, ITEMS, [{"portal": P, "organisation": "Agra", "tenders": [untitled], "error": None}],
                "24-Nov-2026", 1.5, ["by organisation: scrape crashed: X"])
text = out.getvalue()
assert ("  EPC > Cable\n    2 tenders found, 8 more out of date range\n    2026_X_1   1 file\n"
        "        BOQ.xls   https://s3/x\n    2026_X_2   NO FILES (") in text, text
assert "  EPC > Solar PV\n    1 tender found\n" in text, text  # nothing out of range: nothing added
assert "  etender.up.nic.in  SUMMARY  24-Nov-2026  (1.5 min)\n" in text, text
assert re.search(r"Category\s+Searched\s+Tenders\s+With files\s+Out of range\n", text), text
for row in (r"Manufacturing\s+1 kw\s+1\s+1\s+4\n", r"EPC\s+1 kw\s+0\s+0\s+0\n", r"UNTITLED\s+-\s+1\s+1\s+-\n",
            r"TOTAL\s+2\s+2\s+4\n"):
    assert re.search(row, text), (row, text)
assert "Errors: 2\n        EPC > Solar PV: no result table (search captcha?)\n" in text, text

# new portal format: which rows of the list are opened, and when paging stops (fake page, 2 rows per page)
import threading  # noqa: E402
from datetime import date  # noqa: E402

from nic_automation import scraper  # noqa: E402


class FakePage:
    """Stands in for the Playwright page and its Next button; `pages[n]` is what the n-th Next click loads."""
    def __init__(self, pages):
        self.pages, self.clicks, self.page = pages, 0, self

    goto = reload = wait_for_selector = wait_for = wait_for_load_state = lambda self, *a, **kw: None
    set_default_timeout = close = lambda self, *a, **kw: None  # noqa: E731
    nth = get_by_role = lambda self, *a, **kw: self  # noqa: E731
    new_page = lambda self: self  # noqa: E731  (also stands in for the browser context)
    is_disabled = lambda self: False  # noqa: E731
    locator = lambda self, sel: self  # noqa: E731
    filter = lambda self, **kw: self  # noqa: E731
    expect_request = lambda self, f, timeout=0: self  # noqa: E731
    response = lambda self: self  # noqa: E731
    __enter__ = lambda self: self  # noqa: E731
    __exit__ = lambda self, *a: False  # noqa: E731
    ok = True
    value = property(lambda self: self)
    json = lambda self: {"tenderDetailListDto": self.pages[self.clicks]}  # noqa: E731

    def click(self, **kw):
        self.clicks += 1


def v2_run(pages, dates, seen):
    """-> (tender ids kept, Next clicks, listed but out of the window). "X" stands for an excluded tender."""
    scraper._v2_search = lambda page, keyword: (pages[0], sum(len(p) for p in pages))
    # -> (details, the rows of the page as Back loaded them: here the same page again)
    scraper._v2_details = lambda page, tender_id: (None if tender_id == "X" else {"Tender ID": tender_id},
                                                   page.pages[page.clicks])
    item, page = {"category": "EPC", "sub_category": "Solar", "keyword": "road", "tenders": []}, FakePage(pages)
    scraper._v2_keyword(page, "https://x/#/ActiveTenders", item, seen, threading.Lock(), dates)
    return [t["id"] for t in item["tenders"]], page.clicks, item["out_of_range"]


def row(tender_id, day):
    return {"tenderId": tender_id, "publishDate": f"{day}-Dec-2026 12:00 PM"}


D7, D67 = {date(2026, 12, 7)}, {date(2026, 12, 7), date(2026, 12, 6)}
assert v2_run([[row("A", "07"), row("B", "06")], [row("Z", "07")]], D7, set()) == (["A"], 0, 2)  # page ends before the window; 3 listed, 1 in it
assert v2_run([[row("A", "07"), row("X", "07")], [row("C", "07")]], D7, {"A"}) == (["C"], 1, 0)  # seen / excluded skipped
assert v2_run([[row("A", "07"), row("B", "06")], [row("C", "06")]], D67, set()) == (["A", "B", "C"], 1, 0)  # short page ends it
assert v2_run([[row("A", "01"), row("B", "07")], [row("C", "07")]], D7, set()) == (["B", "C"], 1, 1)  # not newest first: read on


# a tender that fails to open: the keyword is searched once more (new tab), B is opened again, nothing twice
def keyword_retry(fail_times):
    """-> (tender ids kept, tenders opened, seen afterwards, the error raised or None)."""
    fails, opened, seen = [fail_times], [], set()
    rows = [row("A", "07"), row("B", "07")]
    scraper._v2_search = lambda page, keyword: (rows, 2)

    def details(page, tender_id):
        opened.append(tender_id)
        if tender_id == "B" and fails[0]:
            fails[0] -= 1
            raise TimeoutError("tender page did not open")
        return {"Tender ID": tender_id}, rows

    scraper._v2_details = details
    item = {"category": "EPC", "sub_category": "Solar", "keyword": "road", "tenders": []}
    try:
        scraper._v2_keyword(FakePage([rows]), "https://x/#/ActiveTenders", item, seen, threading.Lock(), D7)
        error = None
    except TimeoutError as e:
        error = str(e)
    return [t["id"] for t in item["tenders"]], opened, seen, error


with contextlib.redirect_stdout(io.StringIO()):
    assert keyword_retry(1) == (["A", "B"], ["A", "B", "B"], {"A", "B"}, None)  # second try gets B
    # failed twice: the error goes up, A is kept, and B is free for another keyword
    assert keyword_retry(2) == (["A"], ["A", "B", "B"], {"A"}, "tender page did not open")

# new format, organisation flow: of an organisation's rows only the untitled ones inside the window are opened
from nic_automation import org_scraper  # noqa: E402


def org_run(pages, dates, seen):
    """-> (tender ids kept, Next clicks) for an organisation whose tender list has these pages."""
    scraper._v2_details = lambda page, tender_id: ({"Tender ID": tender_id}, page.pages[page.clicks])
    item, page = {"portal": P, "organisation": "Agra", "tenders": [], "error": None}, FakePage(pages)
    org_scraper._v2_org_tenders(page, pages[0], sum(len(p) for p in pages), dates, seen, item)
    assert all(t["category"] == "SPECIAL" and t["organisation"] == "Agra" for t in item["tenders"])
    return [t["id"] for t in item["tenders"]], page.clicks


def org_row(tender_id, day, title, ref="NIT/12"):
    return {**row(tender_id, day), "tenderTitle": title, "tenderRefNo": ref}


assert org_run([[org_row("U1", "07", "NIT/12"), org_row("T1", "07", "Road work")],  # titled: left to the keywords
                [org_row("U2", "07", " nit/12 "), org_row("U3", "06", "NIT/12")],     # U3: before the window, ends it
                [org_row("U4", "07", "NIT/12")]], D7, set()) == (["U1", "U2"], 1)
assert org_run([[org_row("U1", "07", "NIT/12")]], D7, {"U1"}) == ([], 0)  # already captured


# Back loads the page again and same-minute tenders change places: the next one is picked from the new rows
def shuffling_details(page, tender_id):
    return {"Tender ID": tender_id}, [org_row("U2", "07", "NIT/12"), org_row("U3", "07", "NIT/12")]


scraper._v2_details = shuffling_details
shuffled = {"portal": P, "organisation": "Agra", "tenders": [], "error": None}
org_scraper._v2_org_tenders(FakePage([[]]), [org_row("U1", "07", "NIT/12"), org_row("U2", "07", "NIT/12")], 2, D7,
                            set(), shuffled)
assert [t["id"] for t in shuffled["tenders"]] == ["U1", "U2", "U3"], shuffled  # U3 moved onto the page: still taken


# an organisation that fails is tried once more: one item, nothing opened twice, the failed tender opened again
def org_sync(fail_times):
    """-> the items sent for one organisation whose 2nd tender fails to open `fail_times` times."""
    fails, opened, sent = [fail_times], [], []

    def details(page, tender_id):
        opened.append(tender_id)
        if tender_id == "U2" and fails[0]:
            fails[0] -= 1
            raise TimeoutError("tender page did not open")
        return {"Tender ID": tender_id}, TENDERS

    scraper._v2_details = details
    orgs = [{"orgName": "Agra", "orgCount": 2}]
    org_scraper._v2_search = lambda page: (orgs, 1)
    # the tender-count click loads the organisation's tenders, Back loads the organisations again
    org_scraper._v2_load_list = lambda page, click, box_first=False: TENDERS if box_first else orgs
    org_scraper._finish = org_scraper.log_block = lambda *a: None
    org_scraper._v2_untitled(FakePage([[]]), P, D7, set(), sent.append, None)
    return [(i["organisation"], [t["id"] for t in i["tenders"]], bool(i["error"])) for i in sent], opened


TENDERS = [org_row("U1", "07", "NIT/12"), org_row("U2", "07", "NIT/12")]
with contextlib.redirect_stdout(io.StringIO()):
    assert org_sync(1) == ([("Agra", ["U1", "U2"], False)], ["U1", "U2", "U2"])  # second try finishes it
    assert org_sync(2) == ([("Agra", ["U1"], True)], ["U1", "U2", "U2"])  # failed twice: reported, U1 kept


# moving to the next page of organisations can fail too (a captcha box over the Next button): the flow searches
# again from page 1, skips the organisations already done, and stops only after 3 failures in a row
class OrgPage(FakePage):
    """The organisation list: page 1 = Agra, page 2 = Bihar; one untitled tender each."""
    def __init__(self, next_fails, search_fails):
        super().__init__([[]])
        self.at, self.next_fails, self.search_fails, self.searches, self.target = 0, next_fails, search_fails, 0, None

    def locator(self, sel):
        self.target = sel
        return self

    def get_by_role(self, role, **kw):
        self.target = kw.get("name")
        return self

    def filter(self, has_text=None, **kw):
        self.org = has_text
        return self

    def reload(self, **kw):
        self.searches += 1


ORG_PAGES = [[{"orgName": "Agra", "orgCount": 1}], [{"orgName": "Bihar", "orgCount": 1}]]


def org_pages_run(next_fails, search_fails=0):
    page, sent = OrgPage(next_fails, search_fails), []

    def load_list(page, click, box_first=False):
        click()
        if box_first:  # the tender count: this organisation's tenders
            return [org_row(f"U_{page.org}", "07", "NIT/12")]
        if page.target == scraper.V2_NEXT:
            if page.next_fails:
                page.next_fails -= 1
                raise TimeoutError("Locator.click: Timeout 15000ms exceeded")
            page.at = 1
        return ORG_PAGES[page.at]  # Back: the same page again

    def search(page):
        if page.searches > 1 and page.search_fails:  # searching again after a failure can fail too
            page.search_fails -= 1
            raise TimeoutError("Page.reload: Timeout 150000ms exceeded")
        page.at = 0
        return ORG_PAGES[0], 2

    org_scraper._v2_load_list, org_scraper._v2_search = load_list, search
    scraper._v2_details = lambda page, tender_id: ({"Tender ID": tender_id}, [])
    org_scraper._v2_untitled(page, P, D7, set(), sent.append, None)
    return [(i["organisation"], [t["id"] for t in i["tenders"]]) for i in sent], page.searches


with contextlib.redirect_stdout(io.StringIO()):
    assert org_pages_run(0) == ([("Agra", ["U_Agra"]), ("Bihar", ["U_Bihar"])], 1)
    assert org_pages_run(2) == ([("Agra", ["U_Agra"]), ("Bihar", ["U_Bihar"])], 3)  # searched again twice, finished
    assert org_pages_run(3) == ([("Agra", ["U_Agra"]), (None, [])], 3)  # 3 in a row: one error item, Bihar not reached
    assert org_pages_run(1, 1) == ([("Agra", ["U_Agra"]), ("Bihar", ["U_Bihar"])], 3)  # the search again fails once
    assert org_pages_run(1, 5) == ([("Agra", ["U_Agra"]), (None, [])], 3)  # ... and keeps failing: gives up

print("ok")
