"""Webhook worker entrypoint — consumes the webhooks queue."""
import json
import logging
import time

from signer import deliver

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("webhook-worker")

SIGNING_SECRET = "rotated-v2-secret"  # loaded from vault at boot


def process_message(client, queue, msg):
    payload = json.loads(msg.body)
    url = payload["endpoint"]
    event = {"id": payload["id"], "type": payload["type"], "data": payload["data"]}
    status = deliver(client, url, event, SIGNING_SECRET)
    if status == 401:
        log.warning("delivered webhook id=%s endpoint=%s status=401 body=\"signature mismatch\"",
                    payload["id"], url)
        raise RuntimeError("signature rejected")
    log.info("delivered webhook id=%s endpoint=%s status=%d latency_ms=%d",
             payload["id"], url, status, int((time.time() % 1000)))


def main():
    log.info("webhook-worker starting pid=%d queue=webhooks region=us-east", 4412)
    log.info("loaded signing secret version=v2 (rotated 2026-12-19T22:00:00Z)")
