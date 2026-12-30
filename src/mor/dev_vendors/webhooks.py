"""Signed webhook pushes for the fake vendors: never uses `mor.vendor_inbox`, so a fake
cannot sign with the code that checks it."""

import hashlib
import hmac
from collections.abc import Mapping
from typing import Literal

import httpx2


type PushHow = Literal["once", "twice", "bad_signature"]


def sign(secret: str, payload: bytes) -> str:
    """HMAC-SHA256 over the raw body, hex."""
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


async def push_signed(
    outgoing: httpx2.AsyncClient,
    url: str,
    secret: str,
    payload: bytes,
    how: PushHow,
    signature_header: str,
    other_headers: Mapping[str, str] | None = None,
) -> bool:
    """Send `payload` signed in `signature_header`; True if every send answered 200."""
    signature = sign(secret + "-wrong" if how == "bad_signature" else secret, payload)
    headers = {signature_header: signature, "Content-Type": "application/json"}
    if other_headers is not None:
        headers.update(other_headers)
    delivered = True
    for _ in range(2 if how == "twice" else 1):
        try:
            response = await outgoing.post(url, content=payload, headers=headers)
            if response.status_code != 200:
                delivered = False
        except httpx2.TransportError:
            delivered = False
    return delivered
