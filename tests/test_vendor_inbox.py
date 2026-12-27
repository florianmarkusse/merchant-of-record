"""What a vendor's signature may look like (`mor.vendor_inbox`)."""

import hashlib
import hmac

from mor.vendor_inbox import hmac_sha256_signed


def test_a_signature_of_any_text_is_checked_and_never_a_raise() -> None:
    """A header is any text from anyone, and not only ASCII."""
    good = hmac.new(b"secret", b"body", hashlib.sha256).hexdigest()
    assert hmac_sha256_signed("secret", b"body", good)
    assert not hmac_sha256_signed("secret", b"body", "é")
    assert not hmac_sha256_signed("secret", b"body", None)
    assert not hmac_sha256_signed("", b"body", good)
