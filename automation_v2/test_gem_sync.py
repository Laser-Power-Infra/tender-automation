"""gem_sync self-check. No browser, no DB, no network: the page, the PDF download and emit are stubbed.

Run: uv run python -m automation_v2.test_gem_sync
"""
import os
from datetime import date

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from automation_v2 import dispatch, gem_sync, nic_sync  # noqa: E402
from automation_v2.schemas import sync_adapter  # noqa: E402

# a GeM address passes the sync job's own check
assert sync_adapter.validate_python({"portals": ["https://gem.gov.in"], "days": 1}).portals == ["https://gem.gov.in"]


def card(n, start, items="LT XLPE Armoured Power Cable 3.5C x 300 sqmm"):
    return {"bid_no": f"GEM/2026/B/{n}", "href": f"/showbidDocument/{n}", "ra_no": None, "items": items,
            "quantity": "1200", "department": "Ministry of Power, NTPC", "start": start, "end": "28-12-2026 3:00 PM"}


# card -> tender: the NIC tender keys the receivers read
t = gem_sync.to_tender(card(1, "18-12-2026 5:00 PM"), "Manufacturing", "Cables", "Power Cable")
assert t["Tender ID"] == t["reference_no"] == "GEM/2026/B/1" and t["source"] == "GeM"
assert t["Work Description"].startswith("LT XLPE") and t["Organisation Chain"] == "Ministry of Power, NTPC"
assert t["Published Date"] == "18-12-2026 5:00 PM" and t["Bid Submission End Date"] == "28-12-2026 3:00 PM"
assert t["href"] == "https://bidplus.gem.gov.in/showbidDocument/1" and t["Tenders Documents"] == []


class FakeLocator:
    def __init__(self, n):
        self.n = n

    def count(self):
        return self.n

    def click(self):
        page.at += 1


class FakePage:
    """Pages of cards, latest start first, like the real list after the sort."""
    def __init__(self, pages):
        self.pages, self.at = pages, 0

    def evaluate(self, _js):
        return self.pages[self.at]

    def locator(self, sel):
        assert sel == "#light-pagination a.next"
        return FakeLocator(1 if self.at + 1 < len(self.pages) else 0)


gem_sync._search = lambda page, kw: None
gem_sync._first_bid = lambda page: None
gem_sync._wait_list = lambda page, before=None: None
gem_sync._download_pdf = lambda page, tender: [{"name": "x.pdf", "url": "https://s3/x.pdf"}]
gem_sync.published_window = lambda days=0: {date(2026, 12, 18), date(2026, 12, 17)}

page = FakePage([
    [card(1, "18-12-2026 5:00 PM"), card(2, "18-12-2026 9:00 AM"), card(3, "17-12-2026 8:00 PM")],
    [card(4, "17-12-2026 2:00 PM"), card(5, "16-12-2026 6:00 PM"), card(6, "16-12-2026 1:00 PM")],
    [card(7, "15-12-2026 1:00 PM")],  # never read: page 2 already went past the window
])
item = {"category": "Manufacturing", "sub_category": "Cables", "keyword": "Power Cable", "tenders": [], "error": None}
seen = {"GEM/2026/B/2"}  # found under an earlier keyword
gem_sync._keyword(page, item, gem_sync.published_window(), seen)
assert [x["Tender ID"] for x in item["tenders"]] == ["GEM/2026/B/1", "GEM/2026/B/3", "GEM/2026/B/4"], item["tenders"]
assert item["out_of_range"] == 2 and page.at == 1, (item, page.at)
assert all(x["Tenders Documents"] for x in item["tenders"]) and "GEM/2026/B/4" in seen

# nic_sync routes a GeM address to gem_sync, sends one event per keyword after the scrape, NIC portals untouched
sent, called = [], []
dispatch.emit = lambda cid, event, data: sent.append((cid, event, data))
gem_sync.scrape = lambda headless, days: (called.append(("gem", days)) or [
    {"portal": gem_sync.GEM_PORTAL, "category": "Manufacturing", "sub_category": "Cables", "keyword": "Power Cable",
     "tenders": [t], "error": None},
    {"portal": gem_sync.GEM_PORTAL, "category": "Manufacturing", "sub_category": "Conductors", "keyword": "ACSR",
     "tenders": [], "error": "TimeoutError: GeM bid list did not load"}])
nic_sync.scrape = lambda portals, headless, days: called.append(("nic", portals[0])) or []
nic_sync.scrape_untitled = lambda portal, headless, days: []
nic_sync.run("whk_1", ["https://bidplus.gem.gov.in", "https://wbtenders.gov.in"], days=1)
assert called == [("gem", 1), ("nic", "https://wbtenders.gov.in")], called
assert [e for _, e, _ in sent] == ["nic.synced_success", "nic.synced_failed"], sent
assert sent[0][2]["portal"] == "https://bidplus.gem.gov.in" and sent[0][2]["result"][0]["Tender ID"] == "GEM/2026/B/1"

# a crashed GeM browser is reported, and the next portal still runs
sent.clear(), called.clear()
gem_sync.scrape = lambda headless, days: (_ for _ in ()).throw(RuntimeError("browser died"))
nic_sync.run("whk_1", ["https://gem.gov.in", "https://wbtenders.gov.in"])
assert [e for _, e, _ in sent] == ["nic.synced_failed"] and "browser died" in sent[0][2]["error"]
assert called == [("nic", "https://wbtenders.gov.in")]

print("gem_sync: all checks passed")
