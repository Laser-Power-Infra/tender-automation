# tender-executive-automation

Downloads and reads tender documents from government portals (GeM, Tender247, TenderTiger, NIC
eProcurement), uploads the files to S3, and reports each result to the subscriber as a signed webhook.
Jobs come from RabbitMQ.

Running services (`docker-compose.yml`, deployed by GitHub Actions on every push to `main`):

| Service | Queue | Does |
|---|---|---|
| `automation-v2-tasks` (x2) | `automation-v2:tasks` | download jobs (`file.fetched_*`) |
| `automation-v2-parsing` | `automation-v2:parsing` | parsing jobs (`file.parsed_*`) |
| `automation-v2-sync` | `automation-v2:sync` | NIC portal sync (`nic.synced_*`), see below |
| `automation-v2-api` | - | HTTP API on port 4122 |

Webhook format, signatures and the other job payloads: [docs/automation-v2-webhook-events.md](docs/automation-v2-webhook-events.md).

## NIC sync

Searches NIC eProcurement portals (e.g. `https://wbtenders.gov.in`) for the company's keywords, opens
every tender published in the date window, downloads its documents zip, uploads the files to S3, and
sends the tenders as webhooks.

### The job

Publish to `automation-v2:sync`:

```json
{"client_id": "whk_...", "portals": ["https://wbtenders.gov.in"], "days": 2}
```

- `portals`: only the portal address. The code adds the page it needs (`#/ActiveTenders`,
  `#/TendersByOrganisation`).
- `days`: older days to include besides today. `0` or missing = tenders published today only.

### What runs, per portal

1. **Keywords** (`nic_automation/scraper.py`): every keyword in `target_websites.py` (`CATEGORY_CONFIG`),
   one sub-category after another in a single browser (`BROWSERS` in `scraper.py`; more browsers at once
   crashed Docker), a fresh tab per keyword. For each keyword: search, open each tender published in the
   window, read all its fields, download its zip (captcha), upload the files. One webhook per keyword.
   A keyword that fails is tried once more.
2. **Untitled tenders** (`nic_automation/org_scraper.py`): some tenders have only their reference number
   as title, so no keyword finds them. This walks "Tenders by Organisation", opens every organisation's
   tender list and captures the untitled ones in the window. One webhook per organisation that has any.
   An organisation that fails is tried once more.
3. A **SUMMARY** in the log.

Both flows work on the **new portal format** (one page app, `wbtenders.gov.in`, `etender.up.nic.in`)
and on the **old format** (`/nicgep/app` pages). The format is detected when the portal opens.

Every search, every zip, and every 5 list pages need a captcha; `captcha_decoder.py` reads them
(right about 1 time in 4 on the new format, so it tries up to 20 times).

### Webhook

Event `nic.synced_success` (or `nic.synced_failed` when that keyword or organisation hit an error), in the
usual envelope. `data`:

```json
{"type": "NIC_SYNC", "portal": "https://wbtenders.gov.in", "error": null,
 "result": [{"category": "Manufacturing", "sub_category": "Cables", "keyword": "Cable",
             "reference_no": "2026_WBPDC_1050994_1",
             "Tender ID": "2026_WBPDC_1050994_1", "Tender Title": "...", "Work Description": "...",
             "EMD Amount in ₹": "51,012", "...": "every field of the tender page",
             "Tenders Documents": [{"type": "BOQ", "name": "BOQ_2570876.xls", "size_kb": "213",
                                    "url": "https://.../tender-files/2026_WBPDC_1050994_1%2FBOQ_2570876.xls"}]}]}
```

Untitled tenders have `"category": "SPECIAL"`, `"keyword": null`, and an extra `"organisation"` field. `Tenders Documents`
lists only the files that came out of the zip and are on S3.

### Reading the log

One block per keyword or organisation that found tenders, then one table per portal:

```
2026-12-09 11:55:58  wbtenders.gov.in  Manufacturing > Cable
    2 tenders found, 12 more out of date range
    2026_WBPDC_1050994_1   2 files
        TenderDocument.pdf   https://...
        BOQ_2570876.xls      https://...
    2026_WBPDC_1050164_1   NO FILES (captcha not solved)

2026-12-09 11:56:08  wbtenders.gov.in  SUMMARY  29-Nov-2026 .. 09-Dec-2026  (0.6 min)
    Category        Searched   Tenders   With files   Out of range
    Manufacturing   13 kw            2            2             19
    UNTITLED        79 orgs         25           24              -
    TOTAL                           27           26             19
    Errors: 1
        EPC > DI: the website does not accept this keyword: Minimum 3 characters should be entered
```

- **Out of range**: tenders the portal listed for the keywords but published before the window. A tender
  listed under two keywords counts under both.
- A `progress:` line every 5 minutes shows a long run is still going.

### Run it by hand

The same flow as a queue job, from the project folder:

```powershell
uv run python manage.py nic_sync_v2 https://wbtenders.gov.in --days 2 --show
```

- `--days N`: older days to include (default 0 = today only).
- `--show`: open the browsers so you can watch. Without it, `HEADLESS_BROWSER` in `.env` decides.
- `--client-id whk_...`: send the webhooks to that subscriber. **Without it no webhook is sent**;
  scraping, S3 upload and the log still happen.
- Several portals: list them one after another.

On the server: `docker compose exec automation-v2-sync python manage.py nic_sync_v2 https://wbtenders.gov.in --days 2`

**It uploads real files to the S3 bucket in `.env`.** A full run (185 keywords plus all organisations)
takes hours with one browser.

### Change the keywords

`automation_v2/nic_automation/src/nic_automation/target_websites.py`, `CATEGORY_CONFIG`. On the new
format the portal refuses keywords under 3 characters and most special characters (`&`, `(`...): those
show as errors in the SUMMARY (today: `DI`, `MS` and the three with `&`).

### Known limits

- The single-tender download (`NIC_DOWNLOAD` on the tasks queue, `nic_fetch.py`) searches by Tender ID
  on both formats.
- At times the portal slows down to 30-50 s per answer.

## GeM sync

The same sync job also takes GeM: put `https://gem.gov.in` (or `https://bidplus.gem.gov.in`) in `portals`.

```json
{"client_id": "whk_...", "portals": ["https://bidplus.gem.gov.in", "https://wbtenders.gov.in"], "days": 1}
```

`automation_v2/gem_sync.py`, per keyword in `GEM_CATEGORY_CONFIG` (`target_websites.py`; only Laser's cable and
conductor products, since GeM is a product catalogue): searches All Bids (ongoing), sorts by Bid Start Date latest
first, keeps every bid that started in the window (`days` as for NIC), downloads its bid PDF and uploads it to S3.
No captcha, no login. A bid found under two keywords is kept under the first.

Webhooks are the NIC ones (`nic.synced_success` / `nic.synced_failed`, one per keyword) with `portal` =
`https://bidplus.gem.gov.in` and the same tender keys: `Tender ID` (bid no.), `Tender Title` / `Work Description`
(items), `Quantity`, `Organisation Chain` (department), `Published Date` (bid start), `Bid Submission End Date`,
`RA No`, `source: "GeM"`, `Tenders Documents` (the bid PDF).

By hand: `uv run python manage.py nic_sync_v2 https://gem.gov.in --days 1 --show`

## Set up on Windows

```powershell
uv sync --frozen
uv run python -m playwright install chromium
```

Copy `.env.example` to `.env` and fill it in.

If Windows refuses to start `.venv\Scripts\python.exe` ("An Application Control policy has blocked this
file"), the `.venv` was built from Python that `uv` downloaded, which is not signed. Rebuild it from the
python.org Python 3.12 and install again:

```powershell
py -3.12 -m venv --clear .venv
uv sync --frozen
```

## Self-checks

No test framework: each `automation_v2/test_*.py` is a script with plain asserts. CI runs all of them.

```powershell
uv run python -m automation_v2.test_nic_sync
```

## Search agent graphs (`tender_search`)

```text
=== Intelligence Graph ===
graph TD;
        __start__ --> generate_search_plan;
        generate_search_plan --> execute_search;
        execute_search --> __end__;

=== Search Subagent Graph ===
graph TD;
        __start__ --> hybrid_search;
        hybrid_search --> rerank;
        rerank --> __end__;
```
