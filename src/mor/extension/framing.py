"""Which page may show a checkout in a frame (docs/design-in-shop.md §2)."""

import re
from urllib.parse import urlsplit


# What goes into a Content-Security-Policy, so nothing that means something there.
_HOST = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?")


def origin_of(url: str) -> str | None:
    """The origin of a shop's page, as a browser names it. None: the address has none
    that we could name in a policy."""
    try:
        parts = urlsplit(url)
        port = parts.port
        host = (parts.hostname or "").encode("idna").decode("ascii").lower()
    except ValueError:  # a UnicodeError is one too
        return None
    if parts.scheme not in ("http", "https") or _HOST.fullmatch(host) is None:
        return None
    usual = 443 if parts.scheme == "https" else 80
    if port is None or port == usual:
        return f"{parts.scheme}://{host}"
    return f"{parts.scheme}://{host}:{port}"
