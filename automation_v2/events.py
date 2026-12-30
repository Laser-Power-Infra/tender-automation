"""Events a registered webhook can subscribe to.

Receivers match on these exact names, so never rename one. Add new events here;
the API validation and the /webhooks UI both read from this dict.
"""

WEBHOOK_EVENTS: dict[str, str] = {
    "file.fetched_success": "Tender files downloaded and uploaded to S3",
    "file.fetched_failed": "Tender files could not be downloaded",
    "file.parsed_success": "Tender file parsed",
    "file.parsed_failed": "Tender file could not be parsed",
    "result.synced_success": "Tender results scraped from TenderTiger / Tender247",
    "result.synced_failed": "Tender results could not be scraped",
    "nic.synced_success": "NIC portal tenders scraped for one keyword (data.result = tender array)",
    "nic.synced_failed": "NIC portal keyword could not be scraped",
    "docket.tracked_success": "Courier docket tracked (data.result.status = where the parcel is)",
    "docket.tracked_failed": "Courier docket could not be tracked",
}
