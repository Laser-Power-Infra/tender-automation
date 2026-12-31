"""Untitled tenders via "Tenders by Organisation".

Some tenders have no real title: the title is just their Tender Reference Number, so the keyword search
never finds them. This walks every organisation's tender list on a portal, picks those tenders and runs the
same steps as the keyword flow (details page -> captcha -> zip -> unzip -> S3).

Manual run (prints each tender's S3 links); `days` = older days to include besides today:
  python -m nic_automation.org_scraper https://etender.up.nic.in [days]
"""
import json
import os
import re
import sys
import time
from urllib.parse import urljoin, urlparse

from playwright.sync_api import sync_playwright

from nic_automation.captcha_decoder import _model
from nic_automation.scraper import (CHROMIUM_ARGS, MAX_PAGES, NEXT_PAGE, ORGS_SEARCHED, V2_CLICK, V2_NEXT, V2_TIMEOUT,
                                    _finish, _local, _problem, _use_v2_lib, _v2_load_list, _v2_search, _v2_walk,
                                    log, log_block, log_summary, progress, published_col,
                                    published_date, published_window, tender_details, window_label)

ORG_LINK = 'a[title="Tenders by Organisation"]'


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().strip("[]").strip().lower()


def is_untitled(title: str, ref_no: str) -> bool:
    """True when the tender's title is empty or just its reference number."""
    return not _norm(title) or _norm(title) == _norm(ref_no)


def _organisations(page) -> list[tuple[str, str]]:
    """(name, tender list url) of every organisation with a count link."""
    orgs = []
    for tr in page.locator("#table tr.even, #table tr.odd").all():
        tds = tr.locator("td")
        link = tr.locator("a.link2")
        if tds.count() >= 3 and link.count():
            orgs.append((tds.nth(1).inner_text().strip(), urljoin(page.url, link.first.get_attribute("href"))))
    return orgs


def _untitled_rows(page, dates, name: str = "") -> list[dict]:
    """Untitled tenders e-Published on one of `dates` on the current list page: {"id", "ref", "href"}."""
    rows = []
    col = published_col(page)
    trs = page.locator("#table tr.even, #table tr.odd").all()
    for i, tr in enumerate(trs):
        if i and i % 500 == 0:  # a big list takes minutes: show it is not stuck
            log(f"UNTITLED > {name}: reading a big list, {i}/{len(trs)} rows, {len(rows)} untitled so far")
        link = tr.locator("a[title='View Tender Information']")
        tds = tr.locator("td")
        if not link.count() or tds.count() <= max(col, 4):
            continue
        if published_date(tds.nth(col).inner_text()) not in dates:
            continue
        title = link.first.inner_text()
        rest = tds.nth(4).inner_text().replace(title, "")
        refs = re.findall(r"\[([^\]]*)\]", rest)  # [ref no][tender id]
        if len(refs) >= 2 and is_untitled(title, refs[-2]):
            rows.append({"id": refs[-1].strip(), "ref": refs[-2].strip(),
                         "href": urljoin(page.url, link.first.get_attribute("href"))})
    return rows


def _v2_org_tenders(page, rows, total, dates, seen, item) -> None:
    """New-format portal, an organisation's tender list is open (`rows` = its first page): add its untitled
    tenders e-Published in the window to item["tenders"]. The site gives title and ref. no. as two values."""
    opening = []  # the tender being opened

    def claim(r):
        if (published_date(r["publishDate"]) not in dates or not is_untitled(r["tenderTitle"], r["tenderRefNo"])
                or r["tenderId"] in seen):
            return False
        seen.add(r["tenderId"])
        opening[:] = [r["tenderId"]]
        return True

    try:
        for r, details in _v2_walk(page, rows, dates, total, claim):
            opening.clear()
            if details is not None:
                item["tenders"].append({"category": "SPECIAL", "sub_category": None, "keyword": None,
                                        "organisation": item["organisation"], "href": None, "id": r["tenderId"],
                                        **details})
            # an organisation with many untitled tenders takes minutes: show it is not stuck
            progress(f"{item['organisation']}: {len(item['tenders'])} untitled tenders so far")
    except Exception:
        seen.difference_update(opening)  # the tender that failed to open is free again for the second try
        raise


def _v2_untitled(page, portal, dates, seen, finish, extract_and_upload, split=None) -> None:
    """New-format portal: the organisation list (search with no filter = every organisation), then each
    organisation's tenders: its tender count opens them behind a captcha box, Back returns to the same page."""
    def search():
        page.goto(urljoin(portal, "/#/TendersByOrganisation"))
        # after a failure the page is already at this address and goto alone keeps an open captcha box. "commit":
        # the site can take minutes to call the page loaded; the next two lines wait for what matters
        page.reload(wait_until="commit")
        page.wait_for_selector("#btn_Search")
        page.wait_for_load_state("networkidle")  # a Search pressed while the page still loads is ignored
        return _v2_search(page)

    def why(e: Exception) -> str:
        return f"{step}: {type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"

    def close(item) -> None:
        """An organisation is finished: upload its tenders, log them, send its item."""
        nonlocal found
        done.add(item["organisation"])
        for tender in item["tenders"]:
            _finish(tender, extract_and_upload)
        if item["tenders"]:
            log_block(f"UNTITLED > {item['organisation']}", item["tenders"])
        if item["tenders"] or item["error"]:
            finish(item)
        found += len(item["tenders"])
        progress(f"{len(done)}/{total} organisations, {found} untitled tenders")

    def gave_up() -> bool:
        if failed < 3:
            return False
        if held:  # the organisation waiting for its second try keeps what it has
            close(held)
        err = f"stopped after 3 failures in a row, {total - len(done)} organisations not searched"
        log(f"ERROR UNTITLED: {err}")
        finish({"portal": portal, "organisation": None, "tenders": [], "error": err})
        return True

    def search_again() -> bool:
        """Back to a known place after a failure: organisations already done are skipped. False = gave up."""
        nonlocal orgs, total, read, failed, step
        step = "search again"
        while not gave_up():
            try:
                orgs, total = search()
                read = len(orgs)
                return True
            except Exception as e:
                failed += 1
                log(f"ERROR UNTITLED > {why(e)}")
        return False

    step, orgs, total, read, done, failed, found = "search", [], 0, 0, set(split.done if split else ()), 0, 0
    retried, held = set(), None  # organisations given a second try; the item of the one waiting for it
    orgs, total = search()
    read = len(orgs)
    ORGS_SEARCHED[portal] = total
    while True:
        if split and held is None and split.stop(done):
            return
        org = next((o for o in orgs if o["orgName"] not in done), None)
        if org is None:  # this page is finished
            if not total or read >= total:
                return
            step = "next page of organisations"
            try:
                orgs = _v2_load_list(page, lambda: page.locator(V2_NEXT).click(timeout=V2_CLICK))
                read += len(orgs)
            except Exception as e:
                failed += 1
                log(f"ERROR UNTITLED > {why(e)}")
                if not search_again():
                    return
            continue
        name = org["orgName"]
        item = held if held and held["organisation"] == name else \
            {"portal": portal, "organisation": name, "tenders": [], "error": None}
        held, item["error"] = None, None
        try:
            step = "tender count"
            # the row is taken by its place and must show this name: one name can be the start of another
            row = page.locator("table tbody tr").nth(orgs.index(org)).filter(has_text=name)
            rows = _v2_load_list(page, lambda: row.locator("a").click(timeout=V2_CLICK), box_first=True)
            step = "tenders of the organisation"
            _v2_org_tenders(page, rows, org["orgCount"], dates, seen, item)
            step = "back to organisations"
            back = page.get_by_role("button", name="Back", exact=True)
            orgs = _v2_load_list(page, lambda: back.click(timeout=V2_CLICK))
            failed = 0
        except Exception as e:  # keep what was collected; one more try, then on with the next organisation
            item["error"] = why(e)
            failed += 1
            again = name not in retried and failed < 3
            log(f"ERROR UNTITLED > {name}: {item['error']} ({len(item['tenders'])} tenders kept"
                f"{', trying this organisation once more' if again else ''})")
            if again:
                retried.add(name)
                held = item  # the second try adds to the same item; tenders already in it are not opened again
        if held is None:
            close(item)
        if failed and not search_again():  # where the page is now is unknown
            return


class Split:
    """The organisation walk's time limit. `done` starts with the organisations earlier jobs searched and ends with all
    searched so far; `left` says the limit was reached before the last one. At least one is searched per job."""

    def __init__(self, deadline: float, done=()):
        self.deadline, self.start, self.done, self.left = deadline, len(set(done)), set(done), False

    def stop(self, done: set) -> bool:
        self.done = set(done)
        self.left = len(self.done) > self.start and time.monotonic() > self.deadline
        return self.left


def scrape_untitled(portal: str, headless: bool = False, on_org=None, days: int = 0, split: Split | None = None) -> list[dict]:
    """One item per organisation with untitled tenders (or an error): {portal, organisation, tenders, error}.
    Portal-level failure -> a single item with organisation None. `on_org(item)` is called as each finishes."""
    _use_v2_lib()
    from automation_v2.lib.zip_utils import extract_and_upload
    _model()
    host = urlparse(portal).netloc
    _local.ctx = host
    dates = published_window(days)  # today, plus `days` older days when the job asks for them
    items, seen = [], set()
    any_zip = False

    def finish(item):
        items.append(item)
        if on_org:
            on_org(item)

    chrome = os.environ.get("CHROME_PATH")  # the Docker image ships /usr/bin/chromium, not Playwright's build
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=headless, args=CHROMIUM_ARGS,
                                        executable_path=chrome if chrome and os.path.exists(chrome) else None)
            context = browser.new_context()
            page = context.new_page()
            try:
                page.goto(urljoin(portal, "/"))  # the site itself: an old ".../nicgep/app" address is now the login page
                page.wait_for_selector("#SearchDescription, #app", state="attached", timeout=30_000)
                new_ui = not page.locator("#SearchDescription").count()  # the new format is an empty page with #app
                if not new_ui:
                    page.locator(ORG_LINK).first.click(timeout=30_000)
                    page.wait_for_selector("#table", timeout=30_000)
                    orgs = _organisations(page)
            except Exception as e:
                err = f"no 'Tenders by Organisation' list: {type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"
                log(f"ERROR UNTITLED: {err}")
                finish({"portal": portal, "organisation": None, "tenders": [], "error": err})
                browser.close()
                return items
            if new_ui:
                page.set_default_timeout(V2_TIMEOUT)
                try:
                    _v2_untitled(page, portal, dates, seen, finish, extract_and_upload, split)
                except Exception as e:  # e.g. the search captcha never solved: what was sent so far stays sent
                    err = f"organisation flow stopped: {type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"
                    log(f"ERROR UNTITLED: {err}")
                    finish({"portal": portal, "organisation": None, "tenders": [], "error": err})
                browser.close()
                return items
            ORGS_SEARCHED[portal] = len(orgs)
            searched = set(split.done if split else ())
            for oi, (name, href) in enumerate(orgs, 1):
                if name in searched:
                    continue
                if split and split.stop(searched):
                    break
                searched.add(name)
                item = {"portal": portal, "organisation": name, "tenders": [], "error": None}
                try:
                    page.goto(href)
                    page.wait_for_load_state()
                    rows, pages = [], 0
                    while pages < MAX_PAGES:
                        pages += 1
                        rows += [r for r in _untitled_rows(page, dates, name) if r["id"] not in seen]
                        nxt = page.locator(NEXT_PAGE)
                        if not nxt.count():
                            break
                        nxt.first.click()
                        page.wait_for_load_state()
                    for row in rows:
                        seen.add(row["id"])
                        details = tender_details(context, row["href"], row["id"])
                        if details is None:
                            continue
                        any_zip = any_zip or bool(details["zip_path"])
                        item["tenders"].append({"category": "SPECIAL", "sub_category": None, "keyword": None,
                                                "organisation": name, "href": row["href"], "id": row["id"],
                                                **details})
                except Exception as e:  # keep what was collected; go on with the next organisation
                    item["error"] = f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"
                    log(f"ERROR UNTITLED > {name}: {item['error']} ({len(item['tenders'])} tenders kept)")
                for tender in [t for t in item["tenders"] if not t["zip_path"]] if any_zip else []:
                    try:  # once one captcha passed, the session usually downloads without one
                        details = tender_details(context, tender["href"], tender.get("Tender ID") or tender["id"])
                        if details:
                            tender["zip_path"] = details["zip_path"]
                    except Exception as e:
                        _problem(tender.get("Tender ID") or tender["id"], f"retry failed: {type(e).__name__}")
                for tender in item["tenders"]:
                    _finish(tender, extract_and_upload)
                if item["tenders"]:
                    log_block(f"UNTITLED > {name}", item["tenders"])
                if item["tenders"] or item["error"]:
                    finish(item)
                progress(f"{oi}/{len(orgs)} organisations, {sum(len(i['tenders']) for i in items)} untitled tenders")
            browser.close()
    except Exception as e:  # browser crash: report it once for the portal
        err = f"browser crashed: {type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"
        log(f"ERROR UNTITLED: {err}")
        finish({"portal": portal, "organisation": None, "tenders": [], "error": err})
    finally:
        _local.ctx = ""
    return items


assert is_untitled("[DM/Garia/Tender/2026-27/1850]", "DM/Garia/Tender/2026-27/1850")
assert is_untitled(" [ dm/garia/tender/2026-27/1850 ] ", "DM/Garia/Tender/2026-27/1850")
assert is_untitled("[]", "X/1")
assert not is_untitled("[Theme painting work on metro pillars]", "20/2026-27")


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")  # page fields contain ₹, which crashes a cp1252 console
    if len(sys.argv) not in (2, 3):
        sys.exit("usage: python -m nic_automation.org_scraper <portal> [days]")
    days = int(sys.argv[2]) if len(sys.argv) == 3 else 0

    def show(item):
        if item["error"]:
            print(f"{item['organisation']}: ERROR {item['error']}", flush=True)
        for t in item["tenders"]:
            print(json.dumps({"organisation": t["organisation"], "Tender ID": t.get("Tender ID"),
                              "documents": [d["url"] for d in t["Tenders Documents"]]}, ensure_ascii=False), flush=True)

    started = time.monotonic()
    found = scrape_untitled(sys.argv[1], headless=os.environ.get("HEADLESS", "1") != "0", on_org=show, days=days)
    log_summary(sys.argv[1], [], found, window_label(published_window(days)), (time.monotonic() - started) / 60)
