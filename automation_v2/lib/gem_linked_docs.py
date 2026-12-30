"""The documents a GeM bid PDF only links to: the buyer's terms (ATC), the specification and the BOQ file. No DB code.

They are links inside the PDF, nowhere on the list page. Asked for one after the other with a pause, and only from GeM's own
document hosts. A document that does not come is left out: the bid PDF itself must never fail for it.
"""
import logging
import os
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import pdfplumber
import requests

logger = logging.getLogger(__name__)

HOSTS = ("mkp.gem.gov.in", "fulfilment.gem.gov.in", "bidplus.gem.gov.in")  # not admin.gem.gov.in: GeM's general terms, the same for every bid
KINDS = (".pdf", ".xlsx", ".xls", ".csv", ".docx", ".doc")
MAX_DOCS = 8
MAX_BYTES = 40 * 1024 * 1024
PAUSE_S = 2.0
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"


def doc_name(url: str) -> str:
    """File name of a link: the ATC's is inside its query (fileDownloadPath=.../ATC_x.pdf), the others end their path with it."""
    u = urlparse(url)
    inside = (parse_qs(u.query).get("fileDownloadPath") or [""])[0]
    name = unquote(inside or u.path).rsplit("/", 1)[-1]
    return re.sub(r"[^\w.\-]+", "_", name)


def wanted(urls) -> list[str]:
    """The links to fetch: GeM's document hosts, a file we can read, each once (a bid repeats them under every schedule). ATC first."""
    seen, out = set(), []
    for url in urls:
        if not url or url in seen or urlparse(url).scheme != "https" or urlparse(url).hostname not in HOSTS:
            continue
        seen.add(url)
        if Path(doc_name(url)).suffix.lower() in KINDS:
            out.append(url)
    out.sort(key=lambda u: not doc_name(u).upper().startswith("ATC"))  # stable: the others keep the PDF's order
    return out[:MAX_DOCS]


def links_of(pdf_path: str) -> list[str]:
    with pdfplumber.open(pdf_path) as pdf:
        return [link.get("uri") for page in pdf.pages for link in page.hyperlinks]


def _get(session, url: str, dest: str) -> None:
    with session.get(url, stream=True, timeout=60) as res:
        res.raise_for_status()
        size = 0
        with open(dest, "wb") as f:
            for chunk in res.iter_content(64 * 1024):
                if not size and chunk.lstrip()[:15].lower().startswith((b"<!doctype", b"<html")):
                    raise ValueError("GeM answered with a page, not the file")
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ValueError("file too large")
                f.write(chunk)
        if size < 20:
            raise ValueError(f"file too small ({size} bytes)")


def download_linked(pdf_path: str, download_dir: str) -> list[str]:
    """Paths of the documents fetched, possibly none. Never raises."""
    try:
        urls = wanted(links_of(pdf_path))
    except Exception as e:
        logger.warning("links of %s not read: %s", pdf_path, e)
        return []
    session = requests.Session()
    session.headers["User-Agent"] = UA
    paths = []
    for url in urls:
        time.sleep(PAUSE_S)
        dest = os.path.join(download_dir, doc_name(url))
        try:
            _get(session, url, dest)
            paths.append(dest)
        except Exception as e:
            logger.warning("linked document not fetched %s: %s", url, e)
            if os.path.exists(dest):
                os.remove(dest)
    return paths
