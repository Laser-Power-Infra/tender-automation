"""Run one NIC sync by hand: the same nic_sync.run the queue worker calls for a job from V2_SYNC_QUEUE.

  python manage.py nic_sync_v2 https://wbtenders.gov.in --days 2 --show
  python manage.py nic_sync_v2 https://wbtenders.gov.in https://etender.up.nic.in --client-id <id>
"""
import asyncio
import logging
import sys

from django.conf import settings
from django.core.management.base import BaseCommand

from automation_v2 import nic_sync
from automation_v2.schemas import sync_adapter


class Command(BaseCommand):
    help = "v2: scrape NIC portals now (keywords, then untitled tenders by organisation), like one sync-queue job"

    def add_arguments(self, parser):
        parser.add_argument("portals", nargs="+", help="portal URL(s), e.g. https://wbtenders.gov.in")
        parser.add_argument("--days", type=int, default=0, help="older days to include besides today (default 0)")
        parser.add_argument("--client-id", help="send the webhooks to this subscriber; without it nothing is sent")
        parser.add_argument("--show", action="store_true", help="open the browsers visibly for this run")

    def handle(self, *args, **options):
        if sys.platform == "win32":  # daphne (INSTALLED_APPS) switches Windows to the selector loop; Playwright needs proactor
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        logging.getLogger("automation_v2.dispatch").setLevel(logging.WARNING)  # as the worker: one line per webhook is noise
        job = sync_adapter.validate_python({"portals": options["portals"], "days": options["days"]})  # the queue's own check
        if options["show"]:
            settings.HEADLESS_BROWSER = False
        if not options["client_id"]:
            self.stdout.write("No --client-id: tenders are scraped and uploaded, no webhook is sent.")
        nic_sync.run(options["client_id"], job.portals, job.days)
