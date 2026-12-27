import ctypes
import gc
import json
import logging

from django.conf import settings
from django.core.management.base import BaseCommand

from automation_v2 import gem_sync
from automation_v2.consume import get_channel, publish_jobs, run_keeping_alive
from automation_v2.dispatch import client_id_from
from automation_v2.schemas import gem_sync_adapter

logger = logging.getLogger(__name__)


def on_message(ch, method, _properties, body: bytes) -> None:
    try:
        raw = json.loads(body)
        client_id = client_id_from(raw)
        if not client_id:
            raise ValueError("client_id is required")
        job = gem_sync_adapter.validate_python(raw)
    except Exception:
        logger.exception("Bad sync job dropped: %r", body[:200])  # no valid client_id/dates: nobody to notify
        ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
        return
    logger.info("GeM sync start client_id=%s closing %s .. %s", client_id, job.closing_from, job.closing_to)
    try:
        # the scrape runs in a thread so heartbeats keep going; ack after it, so prefetch=1 holds the next job back.
        # A worker killed mid-scrape gets the job redelivered (keywords already sent are sent again).
        more = run_keeping_alive(ch.connection, lambda: gem_sync.run(client_id, job))
        publish_jobs(ch, method.routing_key, more)  # before the ack: what is left is never lost
        logger.info("GeM sync done client_id=%s", client_id)
    except Exception:
        logger.exception("GeM sync failed client_id=%s", client_id)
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
    help = "v2: read GeM's open bids by closing date from the GeM queue and emit nic.synced_* webhooks per day"

    def handle(self, *args, **options):
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        logging.getLogger("automation_v2.dispatch").setLevel(logging.WARNING)
        channel = get_channel(settings.V2_GEM_QUEUE)
        channel.basic_qos(prefetch_count=1)
        channel.basic_consume(queue=settings.V2_GEM_QUEUE, on_message_callback=on_message)
        logger.info("Listening on %s", settings.V2_GEM_QUEUE)
        try:
            channel.start_consuming()
        except KeyboardInterrupt:
            channel.stop_consuming()
            channel.connection.close()
