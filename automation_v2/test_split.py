"""The time limit of a portal search (nic_sync.run_part): nothing lost, nothing searched twice. No browser, DB or network.

Run: uv run python -m automation_v2.test_split
"""
import json
import os
import time

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from automation_v2 import consume, dispatch, nic_sync  # noqa: E402
from automation_v2.schemas import sync_adapter  # noqa: E402
from nic_automation import scraper  # noqa: E402
from nic_automation.org_scraper import Split  # noqa: E402

P = "https://wbtenders.gov.in"
ALL = [("EPC", "Solar", f"k{i}") for i in range(4)] + [("Manufacturing", "Cables", f"k{i}") for i in range(7)]
ORGS = [f"org {i}" for i in range(5)]
PER_JOB = 3
searched, orgs_done, sent = [], [], []
nic_sync.log_summary = lambda *a, **k: None
dispatch.emit = lambda cid, event, data: sent.append((event, data["portal"]))


def fake_scrape(portals, headless, days, only, deadline):
    assert deadline > time.monotonic()
    todo = [k for k in ALL if only is None or k in {tuple(o) for o in only}]
    searched.extend((portals[0], *k) for k in todo[:PER_JOB])
    return [{"portal": portals[0], "category": c, "sub_category": s, "keyword": k, "tenders": [], "error": None,
             **({"left": True} if i >= PER_JOB else {})} for i, (c, s, k) in enumerate(todo)]


def fake_untitled(portal, headless, days, split):
    split.deadline = 0  # time is up after the first organisation
    done = set(split.done)
    for name in ORGS:
        if name in done:
            continue
        if split.stop(done):
            return []
        done.add(name)
        orgs_done.append((portal, name))
    return []


nic_sync.scrape, nic_sync.scrape_untitled = fake_scrape, fake_untitled
# every job goes through JSON and the queue's own check, as on the broker
queue, ran = [{"client_id": "whk_1", "portals": [P, "https://b.gov.in"], "days": 1, "split_minutes": 10, "parts": 2}], 0
while queue:
    queue += json.loads(json.dumps(nic_sync.run_part("whk_1", sync_adapter.validate_python(queue.pop(0)))))
    ran += 1
    assert ran < 60, "the split never ends"
for portal in (P, "https://b.gov.in"):
    assert sorted(s[1:] for s in searched if s[0] == portal) == sorted(ALL), "a keyword was lost or searched twice"
    assert [o for p, o in orgs_done if p == portal] == ORGS
assert len(sent) == 2 * len(ALL), "a keyword left over must not be sent as searched"

# the walk's limit: at least one organisation a job, and what earlier jobs did stays done
s = Split(0, ["a", "b"])
assert not s.stop({"a", "b"}) and s.stop({"a", "b", "c"}) and s.left and s.done == {"a", "b", "c"}
assert not Split(time.monotonic() + 99).stop({"a", "b"})

# the scraper itself: a group that starts past the limit opens no browser and marks its keywords
scraper.sync_playwright = None
group = [{"category": "EPC", "sub_category": "Solar", "keyword": "x"}]
scraper._scrape_group(P, group, set(), None, True, None, None, set(), deadline=time.monotonic() - 1)
assert group[0]["left"] is True

published = []
consume.publish_jobs(type("Ch", (), {"basic_publish": lambda self, ex, q, body, props: published.append((q, json.loads(body), props.delivery_mode))})(), "q", [{"a": 1}])
assert published == [("q", {"a": 1}, 2)]
consume.publish_jobs(None, "q", []), consume.publish_jobs(None, "q", None)

print("split: all checks passed")
