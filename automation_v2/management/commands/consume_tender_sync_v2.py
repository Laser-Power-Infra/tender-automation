import ctypes
import gc
import json
import logging

from django.conf import settings
from django.core.management.base import BaseCommand

from automation_v2 import nic_sync
from automation_v2.consume import get_channel, publish_jobs, run_keeping_alive
from automation_v2.dispatch import client_id_from
from automation_v2.schemas import sync_adapter

logger = logging.getLogger(__name__)


def on_message(ch, method, _properties, body: bytes) -> None:
    try:
        raw = json.loads(body)
        client_id = client_id_from(raw)
        if not client_id:
            raise ValueError("client_id is required")
        job = sync_adapter.validate_python(raw)
    except Exception:
        logger.exception("Bad sync job dropped: %r", body[:200])  # no valid client_id/portals: nobody to notify
        ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
        return
    logger.info("Sync start client_id=%s portals=%s days=%s", client_id, job.portals, job.days)
    try:
        # the scrape runs in a thread so heartbeats keep going; ack after it, so prefetch=1 holds the next job back.
        # A worker killed mid-scrape gets the job redelivered (keywords already sent are sent again).
        job.split_minutes = job.split_minutes or settings.V2_SYNC_SPLIT_MINUTES
        more = run_keeping_alive(ch.connection, lambda: nic_sync.run_part(client_id, job))
        publish_jobs(ch, method.routing_key, more)  # before the ack: what is left is never lost
        logger.info("Sync done client_id=%s", client_id)
    except Exception:
        logger.exception("Sync failed client_id=%s", client_id)
    ch.basic_ack(delivery_tag=method.delivery_tag)
    _release_memory()


def _release_memory() -> None:
    """After a job: Python and the C allocator keep freed memory unless asked to hand it back to the system."""
    gc.collect()
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):  # not glibc (Windows, local runs)
        pass


class Command(BaseCommand):
    help = "v2: scrape NIC portals from the sync queue and emit nic.synced_* webhooks per keyword"

    def handle(self, *args, **options):
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        # one webhook per keyword: ~150 "Webhook sent" lines per website would bury the scrape log; failures still print
        logging.getLogger("automation_v2.dispatch").setLevel(logging.WARNING)
        channel = get_channel(settings.V2_SYNC_QUEUE)
        channel.basic_qos(prefetch_count=1)
        channel.basic_consume(queue=settings.V2_SYNC_QUEUE, on_message_callback=on_message)
        logger.info("Listening on %s", settings.V2_SYNC_QUEUE)
        try:
            channel.start_consuming()
        except KeyboardInterrupt:
            channel.stop_consuming()
            channel.connection.close()
