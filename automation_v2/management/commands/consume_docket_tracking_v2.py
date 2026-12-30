import asyncio
import json
import logging
import sys

from django.conf import settings
from django.core.management.base import BaseCommand

from automation_v2 import docket_track
from automation_v2.consume import get_channel, run_keeping_alive
from automation_v2.dispatch import client_id_from

logger = logging.getLogger(__name__)


def on_message(ch, method, _properties, body: bytes) -> None:
    try:
        raw = json.loads(body)
        client_id = client_id_from(raw)
        if not client_id:
            raise ValueError("client_id is required")
    except Exception:
        logger.exception("Bad docket job dropped: %r", body[:200])  # no client_id: nobody to notify
        ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
        return
    logger.info("Docket tracking start client_id=%s docketNo=%s serviceType=%s",
                client_id, raw.get("docketNo"), raw.get("serviceType"))
    try:
        # the browser runs in a thread so heartbeats keep going; ack after it, so prefetch=1 holds the next job back
        run_keeping_alive(ch.connection, lambda: docket_track.run(client_id, raw))
        logger.info("Docket tracking done docketNo=%s", raw.get("docketNo"))
    except Exception:  # already sent as docket.tracked_failed
        logger.exception("Docket tracking failed docketNo=%s", raw.get("docketNo"))
    ch.basic_ack(delivery_tag=method.delivery_tag)


class Command(BaseCommand):
    help = "v2: track courier dockets from the docket queue and emit one docket.tracked_* webhook per docket"

    def handle(self, *args, **options):
        if sys.platform == "win32":  # daphne (INSTALLED_APPS) switches Windows to the selector loop; Playwright needs proactor
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        channel = get_channel(settings.V2_DOCKET_QUEUE)
        channel.basic_qos(prefetch_count=1)
        channel.basic_consume(queue=settings.V2_DOCKET_QUEUE, on_message_callback=on_message)
        logger.info("Listening on %s", settings.V2_DOCKET_QUEUE)
        try:
            channel.start_consuming()
        except KeyboardInterrupt:
            channel.stop_consuming()
            channel.connection.close()
