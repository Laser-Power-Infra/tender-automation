"""TenderTiger / Tender247 live tender lists (Puja, 28-Dec-26): today's new tenders as each site's own Excel download,
Indian (domestic) and Global (export) lists. No DB code. Same login as the result scrapers; the result flows in
result_scrapers.py are left as they are.

The pages are read with the same kind of tolerant locators as the result scrapers: several candidates, first visible
one wins. The sites change their markup now and then; a step that finds nothing raises, and the sync reports that
list as failed without touching the other lists.
"""
import logging
from pathlib import Path

from django.conf import settings

from .result_scrapers import _download, _tender247_login
from .tender_tiger import _tiger_login

logger = logging.getLogger(__name__)


def _settle(page, ms: int = 2000) -> None:
    page.wait_for_timeout(ms)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass


def _click_first(page, selectors: list[str], what: str, text: str | None = None) -> None:
    """Clicks the first visible match of `selectors`; then, if given, the exact visible text. Raises when none is there."""
    for sel in selectors:
        loc = page.locator(sel).first
        try:
            if loc.count() > 0 and loc.is_visible():
                logger.info("[List] %s via %r", what, sel)
                loc.scroll_into_view_if_needed(timeout=5000)
                loc.click()
                _settle(page)
                return
        except Exception:
            continue
    if text:
        loc = page.get_by_text(text, exact=True).first
        loc.wait_for(state="visible", timeout=15000)
        logger.info("[List] %s via text %r", what, text)
        loc.click()
        _settle(page)
        return
    raise RuntimeError(f"{what}: not found on {page.url}")


def _save(download, fallback: str) -> Path:
    folder = Path(settings.TENDER_PARSING_TEMP_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / f"list-{fallback}-{download.suggested_filename or fallback + '.xlsx'}"
    download.save_as(str(dest))
    if not dest.exists() or dest.stat().st_size == 0:
        raise RuntimeError(f"Excel not captured: {dest}")
    return dest


# --- Tender247 ---

T247_LIST_LINKS = {
    "Domestic": ["a[href='/auth/tender']:has-text('Indian')", "a:has(img[src*='domestic-icon']):has-text('Indian')",
                 "a[href='/auth/tender']"],
    "Export": ["a[href*='global']:has-text('Global')", "a:has(img[src*='global-icon'])", "a:has-text('Global Tender')",
               "a[href*='international']", "a:has-text('International')"],
}


def _t247_open_list(market: str):
    def step(page) -> None:
        # the Tender menu (the result scraper opens the Result menu the same way)
        try:
            _click_first(page, ["li.cursor-pointer:has(img[src*='tender-icon']):has-text('Tender')",
                                "li.cursor-pointer:has-text('Tender'):not(:has-text('Result'))"], "Tender247 Tender menu")
        except RuntimeError:
            pass  # some layouts show the list links without a menu
        _click_first(page, T247_LIST_LINKS[market], f"Tender247 {market} list",
                     text="Indian" if market == "Domestic" else "Global")
    return step


def _t247_today_tenders(page) -> None:
    _click_first(page, ["div.cursor-pointer:has(p:has-text('Today Tenders'))", "div.cursor-pointer:has(img[alt='Today Tenders'])",
                        "div.cursor-pointer:has(p:has-text('New Tenders'))"], "Tender247 Today Tenders", text="Today Tenders")


def _t247_download(market: str):
    def step(page) -> Path:
        loc = page.locator("span:has(img[alt='Download Excel'])")
        if loc.count() == 0:
            loc = page.locator("img[alt='Download Excel']")
        loc.first.wait_for(state="visible", timeout=15000)
        loc.first.scroll_into_view_if_needed(timeout=5000)
        with page.expect_download(timeout=60000) as dl:
            try:
                loc.first.click()
            except Exception:
                loc.first.evaluate("el => el.click()")
        return _save(dl.value, f"t247-{market.lower()}")
    return step


def download_247_list(email: str, password: str, market: str) -> Path:
    return _download(_tender247_login, (_t247_open_list(market), _t247_today_tenders, _t247_download(market)),
                     email, password, f"Tender247 {market} list", viewport={"width": 1920, "height": 1080})


# --- TenderTiger ---

TIGER_LIST_TABS = {
    "Domestic": ["a.tab-item.aiSearchTab[title='Tender']", "a.tab-item.aiSearchTab:has-text('Tender'):not(:has-text('Result'))",
                 "a.tab-item[title='Indian Tenders']"],
    "Export": ["a.tab-item.aiSearchTab[title='Global']", "a.tab-item:has-text('Global')", "a[href*='GlobalTender']",
               "a:has-text('Global Tenders')"],
}


def _tiger_open_list(market: str):
    def step(page) -> None:
        _settle(page)
        _click_first(page, TIGER_LIST_TABS[market], f"TenderTiger {market} list")
    return step


def _tiger_download(market: str):
    def step(page) -> Path:
        parent = page.locator("div.filter-btn-listing-tr")
        parent.first.wait_for(state="visible", timeout=15000)
        loc = parent.locator("span.icon-label.arrow-none")
        loc.first.wait_for(state="visible", timeout=15000)
        loc.first.scroll_into_view_if_needed(timeout=5000)
        with page.expect_download(timeout=60000) as dl:
            try:
                loc.first.click(force=True)
            except Exception:
                loc.first.evaluate("el => el.click()")
        return _save(dl.value, f"tiger-{market.lower()}")
    return step


def download_tiger_list(email: str, password: str, market: str) -> Path:
    return _download(_tiger_login, (_tiger_open_list(market), _tiger_download(market)), email, password, f"TenderTiger {market} list")
