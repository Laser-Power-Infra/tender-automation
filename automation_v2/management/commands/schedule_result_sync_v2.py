"""Hourly TenderTiger / Tender247 result sync (automation_v2/result_scheduler.py).

  python manage.py schedule_result_sync_v2            # waits for the next full hour, then every hour
  python manage.py schedule_result_sync_v2 --now      # one run at once, then every hour
"""
import logging

from django.core.management.base import BaseCommand

from automation_v2 import result_scheduler


class Command(BaseCommand):
    help = "v2: scrape tender results every hour and send them as result.synced_* webhooks (replaces the Kestra flow)"

    def add_arguments(self, parser):
        parser.add_argument("--now", action="store_true", help="run once at start too")

    def handle(self, *args, **options):
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        result_scheduler.run_forever(run_now=options["now"])
