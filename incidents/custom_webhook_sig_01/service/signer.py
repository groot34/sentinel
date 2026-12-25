"""Webhook delivery worker — signs outbound payloads and posts them."""
import json

import hmac
import hashlib


def sign_payload(secret: str, body: bytes) -> str:
    """HMAC-SHA256 over the canonical JSON representation."""
    canonical = json.dumps(json.loads(body), sort_keys=True).encode()
    return hmac.new(secret.encode(), canonical, hashlib.sha256).hexdigest()


def verify_signature(secret: str, body: bytes, signature: str) -> bool:
    """Receiver-side check: HMAC over the RAW body bytes."""
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def deliver(client, url: str, payload: dict, secret: str) -> int:
    body = json.dumps(payload).encode()
    signature = sign_payload(secret, body)
    headers = {"X-Signature-Canonical": signature, "Content-Type": "application/json"}
    resp = client.post(url, data=body, headers=headers)
    return resp.status_code
