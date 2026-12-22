"""result_scheduler self-check. No browser, no DB, no network.

Run: uv run python -m automation_v2.test_result_scheduler
"""
import os
from datetime import datetime, timezone

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from automation_v2 import result_scheduler as s  # noqa: E402

utc = timezone.utc
assert s.next_run(datetime(2026, 12, 18, 2, 14, 9, tzinfo=utc)) == datetime(2026, 12, 18, 3, 0, tzinfo=utc)
assert s.next_run(datetime(2026, 12, 18, 3, 0, 0, tzinfo=utc)) == datetime(2026, 12, 18, 4, 0, tzinfo=utc)
assert s.next_run(datetime(2026, 12, 31, 23, 59, tzinfo=utc)) == datetime(2027, 1, 1, 0, 0, tzinfo=utc)

hooks = [("whk_a", ["result.synced_success", "result.synced_failed"], True), ("whk_b", ["file.fetched_success"], True), ("whk_c", ["result.synced_success"], False)]
assert s.pick_client_id(" whk_env ", hooks) == "whk_env"
assert s.pick_client_id(None, hooks) == "whk_a"
assert s.pick_client_id("", hooks + [("whk_d", ["result.synced_success"], True)]) is None  # two takers: ambiguous
assert s.pick_client_id(None, []) is None


class Fake:
    SOURCES = {"tiger": 1, "t247": 2}
    calls = []

    @classmethod
    def run(cls, cid, sources):
        cls.calls.append((cid, sources))


s._client_id = lambda: "whk_a"
s._once(Fake)
assert Fake.calls == [("whk_a", ["tiger", "t247"])], Fake.calls
s._client_id = lambda: None
s._once(Fake)
assert len(Fake.calls) == 1  # no subscriber: nothing run


def boom(cid, sources):
    raise RuntimeError("x")


Fake.run = staticmethod(boom)
s._client_id = lambda: "whk_a"
s._once(Fake)  # an error does not stop the loop
print("result_scheduler OK")
