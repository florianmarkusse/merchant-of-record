"""How our extension in a shop signs what it asks of us (docs/design-in-shop.md §2). The
same in every extension: `extensions/protocol/signed_requests.json` holds examples."""

import base64
import hashlib
import hmac
import random

from mor.ids import ShopConnectionId
from mor.public_ids import shop_public_id


SHOP_HEADER = "BorderTabby-Shop"
SIGNATURE_HEADER = "BorderTabby-Signature"
SECRET_BYTES = 32


def new_secret(rng: random.Random) -> str:
    return base64.urlsafe_b64encode(rng.randbytes(SECRET_BYTES)).decode().rstrip("=")


def shown_key(connection_id: ShopConnectionId, secret: str) -> str:
    """What the merchant copies into its shop, in one piece: up to the point it says
    which shop, and after it is the secret."""
    return f"{shop_public_id(connection_id)}.{secret}"


def signature(secret: str, method: str, path: str, body: bytes) -> str:
    """HMAC-SHA256 in lowercase hex. No time is in it: one sent again gives nothing but
    the checkout it gave before."""
    signed = f"{method}\n{path}\n".encode() + body
    return hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()


def is_signed(secret: str, method: str, path: str, body: bytes, given: str) -> bool:
    right = signature(secret, method, path, body)
    return hmac.compare_digest(right.encode(), given.encode())
