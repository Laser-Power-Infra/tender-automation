"""list_sync self-check. No browser, no DB, no network: the downloads and emit are stubbed.

Run: uv run python -m automation_v2.test_list_sync
"""
import os
import tempfile
from datetime import datetime
from pathlib import Path

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

import openpyxl  # noqa: E402

from automation_v2 import dispatch, list_sync, result_scheduler  # noqa: E402


def xlsx(rows) -> Path:
    wb = openpyxl.Workbook()
    for r in rows:
        wb.active.append(r)
    path = Path(tempfile.mkdtemp()) / "l.xlsx"
    wb.save(path)
    return path


# Tender247 Indian list: ours kept, accessories and other trades left out, duplicates once, no reference skipped
rows = list_sync.read_list(xlsx([
    ["TID No", "Tender Reference No", "Tender Brief", "Organization", "Tender Value", "EMD", "Due Date", "Location"],
    [111, "WBSEDCL/HT/26<br>RA", "Supply of 11 kV XLPE armoured power cables", "WBSEDCL", "1.5 Cr", "3,00,000", "05-Jan-2027", "Kolkata"],
    [112, "PWD/2026/9", "Construction of road", "PWD", "2 Cr", "", "06-Jan-2027", "Patna"],
    [113, "BSPHCL/22", "Supply of cable jointing kits", "BSPHCL", "", "", "", ""],
    [114, "WBSEDCL/HT/26", "duplicate row", "WBSEDCL", "", "", "", ""],
    [115, None, "ACSR conductor", "X", "", "", "", ""],
    [116, "JBVNL/77", "ACSR Panther conductor supply", "JBVNL", "80 Lakh", "", "10-Jan-2027", "Ranchi"],
]), "Tender247", "Domestic")
assert [r["reference_no"] for r in rows] == ["WBSEDCL/HT/26", "JBVNL/77"], rows
cable, conductor = rows
assert cable["source"] == "Tender247" and cable["market"] == "Domestic" and cable["site_id"] == "111"
assert cable["sub_category"] == "Cables" and conductor["sub_category"] == "Conductors"
assert cable["Tender Value in ₹"] == "15000000" and cable["EMD Amount in ₹"] == "300000"
assert cable["Organisation Chain"] == "WBSEDCL" and cable["Bid Submission End Date"] == "05-Jan-2027"
assert cable["Location"] == "Kolkata" and cable["Tenders Documents"] == []

# Global list: the value stays as listed, never in the rupee field
exp = list_sync.read_list(xlsx([
    ["Tender Reference No", "Tender Description", "Purchaser", "Estimated Cost", "Currency", "Closing Date", "Country"],
    ["KPLC/T/2026/01", "Supply of 33kV aluminium underground cables", "Kenya Power", "2,500,000", "USD", "20-Jan-2027", "Kenya"],
]), "TenderTiger", "Export")
assert len(exp) == 1 and exp[0]["market"] == "Export" and exp[0]["Tender Value in ₹"] == ""
assert exp[0]["Value (as listed)"] == "2,500,000" and exp[0]["Currency"] == "USD" and exp[0]["Location"] == "Kenya"

# a file without the reference or description column is refused
try:
    list_sync.read_list(xlsx([["Foo", "Bar"], [1, 2]]), "Tender247", "Domestic")
    raise AssertionError("missing columns should raise")
except ValueError:
    pass

# run: one event per list (2 sites x 2 markets); a failing list does not stop the others
sent = []
dispatch.emit = lambda cid, event, data: sent.append((event, data["portal"], data.get("error")))


def fake_scrape(source, market):
    if source == "TenderTiger" and market == "Export":
        raise RuntimeError("TenderTiger Export list: not found")
    return [{"reference_no": f"{source}-{market}"}]


list_sync.scrape = fake_scrape
list_sync.run("whk_x")
assert [e for e, _, _ in sent] == ["nic.synced_success"] * 3 + ["nic.synced_failed"], sent
assert sent[0][1] == "https://www.tender247.com" and sent[3][1] == "https://www.tendertiger.com"

# scheduler: live lists at 09:30, 13:30, 17:30 IST, Monday to Saturday only
assert result_scheduler.list_due(datetime(2026, 12, 28, 4, 0))       # Monday 09:30 IST
assert not result_scheduler.list_due(datetime(2026, 12, 28, 5, 0))   # 10:30 IST: results only
assert not result_scheduler.list_due(datetime(2027, 1, 3, 8, 0))     # Sunday
assert result_scheduler.pick_client_id(None, [("whk_n", ["nic.synced_success"], True)], "nic.synced_success") == "whk_n"

print("test_list_sync OK")
