"""gem_sync self-check. No DB, no network: GeM, the PDF and emit are stubbed.

Run: uv run python -m automation_v2.test_gem_sync
"""
import json
import os
from datetime import date, timedelta
from types import SimpleNamespace

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from automation_v2 import dispatch, gem_sync  # noqa: E402
from automation_v2.schemas import gem_sync_adapter  # noqa: E402

D = date(2026, 12, 28)

# item lists as GeM printed them on 27-Dec-26: ours
for text in ("XLPE Cable for Working Voltage up to and Including 1.1 KV Marked To IS 7098 (Part 1)",
             "CABLE, ARM, 11KV, AL, XLPE, 3X185MM2 51310001100051", "507-0280005-00-A, 1C - 400- AL ARMOURED",
             "4 Core X10 SQ MM PVC INSULATED ARMOU", "LOW TENSION ARMOUED UG CABLE OF SIZE 25 SQ. MM X 3 1/2 CORE",
             "4C 35 sqmm XLPE Aluminium Cable", "ACSR DOG CONDUCTOR", "55 SQ.MM. AAAC XLPE covered conductor",
             "Aluminium Conductors For Overhead Transmission Purposes (V2)", "33kV XLPE Power Cable",
             "LED Batten Light (V2),PVC Insulated Electric Cables Marked To IS 1554 (Part 1)", "acsr conductor weasel",
             # written out in full, or named only by size (28-Dec-26: these were dropped)
             "Aluminium Conductor Galvanised Steel Reinforced For Extra High Voltage (400 KV) And Above",
             "All Aluminium Alloy Conductors", "Bare Conductor as per IS 398 (Part 2)",
             "Cable 4 core 25 sqmm", "3.5 Core 300 Sq mm cable", "CABLE 3X95 MM2 AL"):
    assert gem_sync.our_items(text), text
# not ours: accessories, other kinds, and GeM's loose matches
for text in ("Cable Joint Kit Suitable for Cables Up to and Including 33 kV (V2)", "4 Bolt Jumper cone for ACSR Moose",
             "suitable for ACSR Zebra conductor", "ELEPHANT WELDING CABLE", "AAC communication Device",
             "PVC Insulated Copper Cable Single Core with Rigid Conductor (V2) ISI Marked To IS 694", "Cable network tester",
             "Cat 6 UTP Cable Roll 305 Mtr", "Hiring 1 School Bus 16 plus 1 Seater on 12 Hrs 1 Driver 1 Conductor", "", None):
    assert not gem_sync.our_items(text), text


def doc(n, items="XLPE Cable IS 7098", **more):
    return {"b_id": [n], "b_bid_number": [f"GEM/2026/B/{n}"], "bd_category_name": [items], "b_total_quantity": [1200],
            "ba_official_details_deptName": ["NTPC"], "ba_official_details_minName": ["Ministry of Power"],
            "final_start_date_sort": ["2026-12-18T17:00:00Z"], "final_end_date_sort": ["2026-12-28T15:00:00Z"], **more}


t = gem_sync.to_tender(doc(1), "Cables", "cable")
assert t["Tender ID"] == t["reference_no"] == "GEM/2026/B/1" and t["source"] == "GeM"
assert t["Work Description"] == "XLPE Cable IS 7098 | quantity - 1200" and t["Quantity"] == "1200"
assert t["Bid Submission End Date"] == "28-Dec-2026 03:00 PM" and t["Organisation Chain"] == "NTPC||Ministry of Power"
assert t["href"] == "https://bidplus.gem.gov.in/showbidDocument/1"


class Site:
    """`cable` finds 12 bids a day over two pages, one of them not ours; the other words find bid 1 of the day again."""
    def __init__(self, dead=()):
        self.asked, self.dead = [], dead

    def bids(self, word, closing, page):
        self.asked.append((word, closing, page))
        if closing[0] in self.dead:
            raise gem_sync.GemError("no answer")
        base = closing[0].toordinal() * 100
        if word != "cable":
            return 1, [doc(base)]
        every = [doc(base + i, "ELEPHANT WELDING CABLE" if i == 3 else "XLPE Cable IS 7098") for i in range(12)]
        every[5] = doc(9, b_bid_number=["GEM/2026/R/9"])  # a reverse auction is not a new tender
        return 12, every[(page - 1) * 10:page * 10]


none = lambda site, tender: []  # noqa: E731
site = Site()
items, left = gem_sync.scrape((D, D + timedelta(days=2)), site=site, documents=none)
assert left is None and [i["day"] for i in items] == [D, D + timedelta(days=1), D + timedelta(days=2)]
assert [len(i["tenders"]) for i in items] == [10, 10, 10], [len(i["tenders"]) for i in items]

# past the limit: the day begun is finished, whole days are left over, and they are shared out nearest first
items, left = gem_sync.scrape((D, D + timedelta(days=6)), deadline=0, site=Site(), documents=none)
assert len(items) == 1 and left == D + timedelta(days=1)
assert gem_sync.split_days(left, D + timedelta(days=6), 2) == [(D + timedelta(days=1), D + timedelta(days=3)), (D + timedelta(days=4), D + timedelta(days=6))]
assert gem_sync.split_days(D, D, 4) == [(D, D)]
for n in range(1, 16):  # every day once, none twice, never more jobs than asked for
    for parts in (1, 2, 3, 8):
        got = gem_sync.split_days(D, D + timedelta(days=n - 1), parts)
        days = [a + timedelta(days=i) for a, b in got for i in range((b - a).days + 1)]
        assert days == [D + timedelta(days=i) for i in range(n)] and len(got) <= parts, (n, parts, got)

# a word GeM does not answer for costs only that word: the conductor words still run that day
class HalfDead(Site):
    def bids(self, word, closing, page):
        if word == "cable":
            raise gem_sync.GemError("no answer for cable")
        return super().bids(word, closing, page)


items, _ = gem_sync.scrape((D, D), site=HalfDead(), documents=none)
assert len(items[0]["tenders"]) == 1 and "cable" in items[0]["error"], items

# the open-ended window is one search
site = Site()
items, left = gem_sync.scrape((D + timedelta(days=29), D + timedelta(days=400)), deadline=0, site=site, documents=none)
assert len(items) == 1 and left is None and {c for _, c, _ in site.asked} == {(D + timedelta(days=29), D + timedelta(days=400))}

# run: one event per day, a day GeM did not answer is a failure, and the rest goes on as jobs the queue accepts
sent = []
dispatch.emit = lambda cid, event, data: sent.append((event, len(data["result"]), data["portal"]))
gem_sync.today_ist = lambda: D
real = gem_sync.scrape
gem_sync.scrape = lambda closing, deadline: real(closing, None, Site(dead=(D,)), none)
job = gem_sync_adapter.validate_python({"client_id": "whk_1", "closing_from": "2026-12-20", "closing_to": "2026-12-29"})
assert gem_sync.run("whk_1", job) == []
assert sent == [("nic.synced_failed", 0, gem_sync.GEM_PORTAL), ("nic.synced_success", 10, gem_sync.GEM_PORTAL)], sent
gem_sync.scrape = lambda closing, deadline: real(closing, 0, Site(), none)
more = gem_sync.run("whk_1", gem_sync_adapter.validate_python({"closing_from": "2026-12-28", "closing_to": "2027-01-03", "parts": 3}))
assert [m["closing_from"] for m in more] == ["2026-12-29", "2026-12-31", "2027-01-02"] and more[-1]["closing_to"] == "2027-01-03", more
assert all(gem_sync_adapter.validate_python(json.loads(json.dumps(m))).parts == 3 and m["client_id"] == "whk_1" for m in more)
for bad in ({}, {"closing_from": "2026-12-28"}, {"closing_from": "2026-12-28", "closing_to": "2026-12-27"},
            {"closing_from": "2026-12-28", "closing_to": "2026-12-28", "split_minutes": 60}):
    try:
        gem_sync_adapter.validate_python(bad)
        raise AssertionError(f"should reject {bad}")
    except ValueError:
        pass


# the site: an error page once, then the list; "No data found" is no bids
class Http:
    def __init__(self, answers):
        self.answers, self.headers, self.cookies, self.posts = answers, {}, SimpleNamespace(clear=lambda: None), []

    def get(self, url, timeout):
        return SimpleNamespace(ok=True, status_code=200, text="var x = {'csrf_bd_gem_nk' : 'abc123'}")

    def post(self, url, timeout, headers, data):
        self.posts.append(data)
        answer = self.answers.pop(0)
        return SimpleNamespace(json=lambda: json.loads(answer))


http = Http(["<html>slow down</html>", json.dumps({"code": 200, "response": {"response": {"numFound": 1, "docs": [doc(1)]}}})])
assert gem_sync.GemSite(http, pause=0).bids("cable", (D, D), 1)[0] == 1 and len(http.posts) == 2
asked = json.loads(http.posts[1]["payload"])
assert http.posts[1]["csrf_bd_gem_nk"] == "abc123" and asked["filter"]["byEndDate"] == {"from": "2026-12-28", "to": "2026-12-28"}
assert gem_sync.GemSite(Http([json.dumps({"code": 404})]), pause=0).bids("AL59", (D, D), 1) == (0, [])
try:
    gem_sync.GemSite(Http(["<html>"] * 9), pause=0).bids("cable", (D, D), 1)
    raise AssertionError("an error page every time is an error")
except gem_sync.GemError:
    pass


# a list page without the token (the office server, 28 to 30-Dec-26): the browser takes over, for the PDF too, and is closed
class NoToken(Http):
    def get(self, url, timeout):
        return SimpleNamespace(ok=True, status_code=200, text="<title>x</title>")


class Browser:
    made = []

    def __init__(self, html='<script>var x = {"csrf_bd_gem_nk": "def456"}</script>'):
        self.html, self.posts, self.closed = html, [], False
        Browser.made.append(self)

    def open(self):
        return 200, self.html

    def post(self, path, data):
        self.posts.append((path, data))
        return json.dumps({"code": 200, "response": {"response": {"numFound": 1, "docs": [doc(1)]}}})

    def get(self, path):
        return b"%PDF-1.7" if path == "/showbidDocument/1" else b"<html>"

    def close(self):
        self.closed = True


http = NoToken([])
site = gem_sync.GemSite(http, pause=0, browser=Browser)
assert site.bids("cable", (D, D), 1)[0] == site.bids("XLPE", (D, D), 1)[0] == 1 and not http.posts
assert len(Browser.made) == 1 and [d["csrf_bd_gem_nk"] for _, d in Browser.made[0].posts] == ["def456", "def456"]
assert site.pdf(1) == b"%PDF-1.7" and site.pdf(2) == b""
site.close()
assert Browser.made[0].closed and site.browser is None
# no token there either: the error says what GeM showed, without the page's scripts
try:
    gem_sync.GemSite(NoToken([]), pause=0, browser=lambda: Browser("<script>var a</script><h1>Site under maintenance</h1>")).bids("cable", (D, D), 1)
    raise AssertionError("no token anywhere is an error")
except gem_sync.GemError as e:
    assert "it shows: Site under maintenance" in str(e), e


# a page that never opens is tried in full once, then once a word; a search that fails leaves the next word all its tries
tries = []
site = gem_sync.GemSite(NoToken([]), pause=0, browser=lambda: tries.append(1) or Browser("<h1>Closed</h1>"))
for word in ("cable", "XLPE"):
    try:
        site.bids(word, (D, D), 1)
        raise AssertionError("closed is an error")
    except gem_sync.GemError:
        pass
assert site.shut and len(tries) == 1  # one browser, kept
site = gem_sync.GemSite(Http(["<html>"] * 9), pause=0)
try:
    site.bids("cable", (D, D), 1)
except gem_sync.GemError:
    pass
assert not site.shut and len(site.http.posts) == gem_sync.TRIES


# a browser that does not start is an answer too, not a crash
def no_browser():
    raise RuntimeError("no Chromium")


try:
    gem_sync.GemSite(NoToken([]), pause=0, browser=no_browser).bids("cable", (D, D), 1)
    raise AssertionError("no browser is an error")
except gem_sync.GemError as e:
    assert "no Chromium" in str(e), e

print("gem_sync: all checks passed")
