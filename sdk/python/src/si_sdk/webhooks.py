"""Verify signed SI webhook deliveries."""

import hashlib
import hmac
import time

SIGNATURE_HEADER = "X-SI-Signature"
TIMESTAMP_HEADER = "X-SI-Timestamp"


def verify_webhook(
    secret: str, timestamp: str, body: bytes, signature: str, tolerance: float = 300,
) -> bool:
    """True when ``signature`` is SI's HMAC of the raw body and the timestamp is recent.

    ``signature`` is the ``X-SI-Signature`` header (``sha256=<hex>``) and ``timestamp`` the
    Unix seconds SI signed with. Deliveries older than ``tolerance`` seconds are rejected so a
    captured request cannot be replayed; pass the body exactly as received, before parsing.
    """
    try:
        sent = int(timestamp)
    except (TypeError, ValueError):
        return False
    if abs(time.time() - sent) > tolerance:
        return False
    digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return hmac.compare_digest("sha256=" + digest.hexdigest(), signature)
