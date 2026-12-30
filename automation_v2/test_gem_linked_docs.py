"""uv run python -m automation_v2.test_gem_linked_docs  (no DB, no network, no browser)"""
import os
import tempfile

from .lib import gem_linked_docs as g

ATC = "https://fulfilment.gem.gov.in/contract/slafds?fileDownloadPath=SLA_UPLOAD_PATH/2026/Dec/GEM_1/CLM0010/ATC_f7a2_CE@Procurement1.pdf"
SPEC = "https://mkp.gem.gov.in/uploaded_documents/51/OrderItem/BoqDocument/2026/12/3/spec_1.pdf"
LINKS = [
    SPEC, SPEC, None, ATC,
    "https://admin.gem.gov.in/apis/v1/gtc/pdfByDate/?date=20261205",  # GeM's general terms
    "https://mkp.gem.gov.in.example.com/a.pdf", "http://mkp.gem.gov.in/a.pdf", "https://bidplus.gem.gov.in/all-bids",
]

assert g.doc_name(ATC) == "ATC_f7a2_CE_Procurement1.pdf"
assert g.wanted(LINKS) == [ATC, SPEC], g.wanted(LINKS)
assert len(g.wanted(f"https://mkp.gem.gov.in/{i}.pdf" for i in range(30))) == g.MAX_DOCS


class Res:
    def __init__(self, body): self.body = body
    def __enter__(self): return self
    def __exit__(self, *_): pass
    def raise_for_status(self): pass
    def iter_content(self, _n): return iter([self.body])


class Session:
    def __init__(self): self.headers = {}
    def get(self, url, **_): return Res(b"<!DOCTYPE html><p>busy" if url == SPEC else b"%PDF-1.4 terms and conditions")


g.PAUSE_S, g.requests.Session, real_links = 0, Session, g.links_of
g.links_of = lambda _p: LINKS
with tempfile.TemporaryDirectory() as d:
    # the page GeM shows instead of a file is not kept, and does not stop the ATC
    assert [os.path.basename(p) for p in g.download_linked("x.pdf", d)] == ["ATC_f7a2_CE_Procurement1.pdf"]
    assert os.listdir(d) == ["ATC_f7a2_CE_Procurement1.pdf"]
g.links_of = real_links
assert g.download_linked("/not/there.pdf", "/tmp") == []  # never fails the bid PDF
print("gem linked docs ok")
