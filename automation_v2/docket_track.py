"""Track one courier docket and send where the parcel is as one docket.tracked_* webhook to the job's client_id.
Jobs come from V2_DOCKET_QUEUE (consume_docket_tracking_v2): {"client_id", "docketNo", "serviceType"}.
"""
import re

from django.conf import settings

from . import dispatch
from .docket_tracking import indiapost
from .schemas import docket_adapter

# serviceType, capitals and digits only ("India Post" -> "INDIAPOST"), to the courier's tracker.
# A tracker takes a list of docket numbers and gives one {"status", "lastEvent" or "error"} each.
TRACKERS = {"INDIAPOST": indiapost.track}


def run(client_id: str | None, raw: dict) -> None:
    """data = {"docketNo", "serviceType", "result": {"status"}, "error"}; a docket with no status yet is a failure."""
    ids = {"docketNo": raw.get("docketNo"), "serviceType": raw.get("serviceType")}
    with dispatch.job_events("docket.tracked", client_id, **ids) as outcome:
        job = docket_adapter.validate_python(raw)
        tracker = TRACKERS.get(re.sub(r"[^A-Z0-9]", "", job.serviceType.upper()))
        if not tracker:
            raise ValueError(f"no tracker for serviceType {job.serviceType!r}")
        # The tracker has closed its browser by the time it returns: Django refuses the webhook lookup inside one.
        found = tracker([job.docketNo], headless=settings.HEADLESS_BROWSER)[0]
        if found.get("status"):
            outcome.succeed({"status": found["status"]})
        else:
            outcome.fail(found.get("error") or found.get("lastEvent") or "no status")
