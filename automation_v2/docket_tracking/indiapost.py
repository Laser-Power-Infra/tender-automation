"""Track India Post consignments on indiapost.gov.in, the way a person does.

    uv run python -m automation_v2.docket_tracking.indiapost EY808951410IN [EY814890873IN ...]

Opens the home page, types the number, reads the CAPTCHA with ddddocr, clicks
Track, and takes the tracking data from the site's own answer to that click.
The result page draws its text on canvas, so the page itself cannot be read.
"""
import base64
import json
import os
import re
import sys
from datetime import datetime
from functools import lru_cache

import ddddocr
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import expect, sync_playwright

HOME = "https://www.indiapost.gov.in/"
CAPTCHA_ATTEMPTS = 5

# Same five values as DOCKET_STATUS_OPTIONS on the PBG page.
STATUS_BY_EVENT_CODE = {
    "ITEM_BOOK": "Booked",
    "ITEM_INVOICE": "Out for Delivery",
    "ITEM_DELIVERY": "Delivered",
}
# shortcut: a return is spotted from the event wording because no returned parcel
# has been seen yet; switch to its event code once one shows up.
RETURN_WORDS = re.compile(r"\breturn|\bRTO\b", re.IGNORECASE)


@lru_cache(maxsize=1)
def _model():
    # Same model setup as nic_automation/captcha_decoder.py in tender-executive-automation.
    return ddddocr.DdddOcr(show_ad=False, beta=True)


def solve_captcha(image: bytes) -> str:
    return _model().classification(image)


def parse_answer(text: str) -> dict:
    """The site answers in numbered lines ('1:{...}'); the one holding "success" is the tracking answer."""
    for line in text.splitlines():
        payload = line.partition(":")[2]
        try:
            value = json.loads(payload)
        except ValueError:
            continue
        if isinstance(value, dict) and "success" in value:
            return value
    raise ValueError("India Post sent no tracking answer")


def _when(event: dict) -> datetime:
    # The site marks these "Z" but they are Indian clock time, so the clock value is shown as it is.
    return datetime.fromisoformat(event["date"])


def read_tracking(number: str, answer: dict) -> dict:
    """Turns the site's answer into the status and last-event line the PBG row shows.

    A status of None means "leave the status on the row as it is".
    """
    data = answer.get("data")
    events = data.get("tracking_details") or [] if isinstance(data, dict) else []
    if not events:
        reason = "No tracking events yet" if answer.get("success") else answer.get("message") or "No answer"
        return {"docketNo": number, "status": None, "lastEvent": reason, "booking": None, "events": []}

    latest = max(events, key=_when)
    if any(RETURN_WORDS.search(event.get("event", "")) for event in events):
        # A parcel that went back to the sender also ends as delivered, so the return wins.
        status = "Returned"
    elif (data.get("del_status") or {}).get("del_status") == "Delivered":
        status = "Delivered"
    else:
        status = STATUS_BY_EVENT_CODE.get(latest.get("eventcode"), "In Transit")
    last_event = ", ".join(
        filter(None, [latest.get("event"), latest.get("office"), _when(latest).strftime("%d/%m/%Y %H:%M")])
    )
    if latest.get("remarks"):
        last_event += f" ({latest['remarks']})"
    return {
        "docketNo": number,
        "status": status,
        "lastEvent": last_event,
        "booking": data.get("booking_details"),
        "events": events,
    }


def _is_track_answer(response) -> bool:
    return response.request.method == "POST" and "captchaId" in (response.request.post_data or "")


def _track_one(page, number: str, first: bool) -> dict:
    if not re.fullmatch(r"[A-Z0-9]{9,20}", number):
        raise ValueError("not a consignment number")
    page.goto(HOME, wait_until="domcontentloaded", timeout=90_000)
    if first:
        try:  # the language pop-up covers the form on the first visit
            page.get_by_role("button", name=re.compile("English")).first.click(timeout=15_000)
        except PlaywrightTimeoutError:
            pass
    captcha = page.locator('img[alt="CAPTCHA"]').first
    captcha.wait_for(timeout=60_000)  # it appears once the page's scripts run; typing earlier is lost
    box = page.locator("#hero-track-input")
    box.click()
    box.press_sequentially(number, delay=40)

    for tries in range(1, CAPTCHA_ATTEMPTS + 1):
        src = captcha.get_attribute("src") or ""
        # An empty read is still submitted: a wrong answer is what brings a new image.
        guess = solve_captcha(base64.b64decode(src.partition(",")[2])) or "0"
        entry = page.locator("#captcha-input")
        entry.click()
        entry.press_sequentially(guess, delay=40)
        with page.expect_response(_is_track_answer, timeout=60_000) as answer:
            # Two Track buttons exist; only one shows at this window width.
            page.locator('button[type="submit"]:visible', has_text="Track").first.click()
        reply = parse_answer(answer.value.text())
        if reply.get("error") != "captcha_failed":
            return read_tracking(number, reply) | {"captchaTries": tries}
        expect(captcha).not_to_have_attribute("src", src, timeout=30_000)
    raise RuntimeError(f"CAPTCHA not read in {CAPTCHA_ATTEMPTS} tries")


def track(numbers: list[str], headless: bool = True) -> list[dict]:
    """Looks each number up in one browser. A number that fails gets an "error" and the rest still run."""
    results = []
    with sync_playwright() as pw:
        chrome = os.environ.get("CHROME_PATH")  # the Docker image ships /usr/bin/chromium, not Playwright's build
        browser = pw.chromium.launch(headless=headless, args=["--disable-dev-shm-usage"],  # Docker's /dev/shm is 64 MB
                                     executable_path=chrome if chrome and os.path.exists(chrome) else None)
        try:
            page = browser.new_page(viewport={"width": 1366, "height": 900})
            for index, raw in enumerate(numbers):
                number = re.sub(r"\s+", "", raw).upper()
                # The site sometimes never shows its CAPTCHA, so a failed lookup gets one more page load.
                for last_try in (False, True):
                    try:
                        results.append(_track_one(page, number, first=index == 0))
                        break
                    except Exception as error:  # one bad number must not lose the others
                        if last_try or isinstance(error, ValueError):
                            message = f"{type(error).__name__}: {error}".splitlines()[0]
                            results.append({"docketNo": number, "status": None, "error": message})
                            break
        finally:
            browser.close()
    return results


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("Usage: python -m automation_v2.docket_tracking.indiapost <consignment number> [...]")
    found = track(sys.argv[1:])
    # Only the number and status are printed for now; track() still returns the events.
    keep = ("docketNo", "status", "error")
    print(json.dumps([{key: result[key] for key in keep if key in result} for result in found], indent=2))
    sys.exit(1 if any("error" in result for result in found) else 0)
