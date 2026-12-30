"""Docket tracking self-check. No DB, no network, no browser: the tracker and emit are stubbed.

Run: uv run python -m automation_v2.test_docket_tracking
"""
import os

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from automation_v2 import dispatch, docket_track  # noqa: E402
from automation_v2.docket_tracking.indiapost import parse_answer, read_tracking  # noqa: E402


def event(code, text, date, office="Kolkata NSH", remarks=""):
    return {"date": date, "office": office, "eventcode": code, "event": text, "remarks": remarks}


BOOKED = event("ITEM_BOOK", "Item Booked", "2026-12-23T14:29:32.696Z", "Nabadiganta IT SO")
DISPATCHED = event("BAG_DISPATCH", "Item Dispatched", "2026-12-25T02:41:32.772Z")
OUT = event("ITEM_INVOICE", "Taken out for delivery", "2026-12-28T10:15:45.41Z", "Banjara Hills DC")
DELIVERED = event("ITEM_DELIVERY", "Item Delivered(Addressee)", "2026-12-28T16:51:24Z", "Banjara Hills DC", "Article Delivered to medam")


def answer(events, delivered=False):
    return {"success": True, "data": {"booking_details": {"article_number": "EY000000000IN"}, "tracking_details": events,
                                      "del_status": {"del_status": "Delivered" if delivered else ""}}}


def status(events, delivered=False):
    return read_tracking("EY000000000IN", answer(events, delivered))["status"]


# the site's answer: numbered lines, the one holding "success" is the tracking answer
text = '0:{"a":"$@1","f":"","b":"abc"}\n1:{"data":[],"success":false,"error":"captcha_failed"}\n'
assert parse_answer(text)["error"] == "captcha_failed"
try:
    parse_answer('0:{"a":"$@1"}\n1:"v1.token"\n')
    raise AssertionError("no answer line is an error")
except ValueError:
    pass

# status from the events, whatever order they come in
assert status([BOOKED]) == "Booked"
assert status([BOOKED, DISPATCHED]) == "In Transit"
assert status([OUT, DISPATCHED, BOOKED]) == "Out for Delivery"
assert status([DELIVERED, OUT, DISPATCHED, BOOKED], delivered=True) == "Delivered"
assert read_tracking("EY000000000IN", answer([BOOKED, DELIVERED, OUT], delivered=True))["lastEvent"] == \
    "Item Delivered(Addressee), Banjara Hills DC, 28/12/2026 16:51 (Article Delivered to medam)"
# a failed delivery is in transit again; a parcel delivered back to the sender is returned, not delivered
assert status([event("ITEM_NONDEL", "Item not delivered - Door Locked", "2026-12-28T15:00:00Z"), OUT, BOOKED]) == "In Transit"
assert status([event("ITEM_DELIVERY", "Item Delivered", "2026-12-31T12:00:00Z"),
               event("ITEM_RETURN", "Item Returned", "2026-12-29T10:00:00Z"), OUT, BOOKED], delivered=True) == "Returned"
# nothing to read: no status, and the reason
empty = read_tracking("EY000000000IN", answer([]))
assert empty["status"] is None and empty["lastEvent"] == "No tracking events yet"
refused = read_tracking("X", {"data": [], "success": False, "message": "No record found", "error": "x"})
assert refused["status"] is None and refused["lastEvent"] == "No record found"

# the queue job: one docket, one docket.tracked_* event to the job's client_id
sent, asked = [], []
dispatch.emit = lambda client_id, name, data: sent.append((client_id, name, data))


def tracker(found):
    def track(numbers, headless):
        asked.append(numbers)
        return [found]
    return track


def run(found, **job):
    sent.clear()
    docket_track.TRACKERS["INDIAPOST"] = tracker(found)
    try:
        docket_track.run("whk_1", {"client_id": "whk_1", "docketNo": "EY808951410IN", "serviceType": "India Post", **job})
    except Exception:
        pass  # the worker logs it; the event has gone out
    assert len(sent) == 1 and sent[0][0] == "whk_1"
    return sent[0][1], sent[0][2]


name, data = run({"docketNo": "EY808951410IN", "status": "Delivered", "lastEvent": "Item Delivered", "events": [1, 2]})
assert name == "docket.tracked_success" and asked[-1] == ["EY808951410IN"]
assert data == {"docketNo": "EY808951410IN", "serviceType": "India Post", "result": {"status": "Delivered"}, "error": None}
assert run({"status": "In Transit"}, serviceType="india_post")[0] == "docket.tracked_success"  # spelling of the courier
# no status is a failure with the reason, so the receiver leaves its own status alone
name, data = run({"status": None, "lastEvent": "No tracking events yet"})
assert name == "docket.tracked_failed" and data["result"] is None and data["error"] == "No tracking events yet"
assert run({"status": None, "error": "RuntimeError: CAPTCHA not read in 5 tries"})[1]["error"] == "RuntimeError: CAPTCHA not read in 5 tries"
# a courier with no tracker, and a job without its docket number
asked.clear()
name, data = run({"status": "Delivered"}, serviceType="DTDC")
assert name == "docket.tracked_failed" and "no tracker for serviceType 'DTDC'" in data["error"] and not asked
name, data = run({"status": "Delivered"}, docketNo="")
assert name == "docket.tracked_failed" and data["docketNo"] == "" and not asked

print("docket_tracking: all checks passed")
