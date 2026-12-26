"""Secrets in our database, encrypted (docs/design-storefront.md §9): a shop's tokens
and our app's own keys. AES-256-GCM, so a changed or moved value does not open.

Each value is bound to its `place`, the row and column it is stored in, so one copied
to another row is refused. Keys are numbered: the highest seals, all of them open, and
the number is stored beside the value. A new key is added in front of the old one,
which goes once no row names it."""

import random
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


KEY_BYTES = 32
NONCE_BYTES = 12


@dataclass(frozen=True)
class SecretKey:
    number: int
    key: bytes = field(repr=False)


@dataclass(frozen=True)
class SecretKeys:
    current: SecretKey
    older: tuple[SecretKey, ...]


@dataclass(eq=False)
class CannotOpen(Exception):
    """A sealed value that no key of ours opens: the key is missing from `.env`, or
    the row was changed by hand."""

    place: str
    sealed_with: int


def parse_secret_keys(text: str) -> SecretKeys:
    """`SECRET_KEYS`: `number:key` pairs, comma-separated, each key 32 bytes in hex.
    A bad value is an operator's mistake at startup, so it raises, without the key."""
    keys: list[SecretKey] = []
    numbers: set[int] = set()
    for pair in text.split(","):
        number_text, _, key_text = pair.strip().partition(":")
        try:
            number = int(number_text)
            key = bytes.fromhex(key_text)
        except ValueError:
            raise ValueError("SECRET_KEYS: not `number:hex` pairs") from None
        if number < 1 or number in numbers or len(key) != KEY_BYTES:
            raise ValueError(
                f"SECRET_KEYS: key {number} is doubled, below 1"
                f" or not {KEY_BYTES} bytes"
            )
        numbers.add(number)
        keys.append(SecretKey(number, key))
    keys.sort(key=_number, reverse=True)
    return SecretKeys(keys[0], tuple(keys[1:]))


def _number(key: SecretKey) -> int:
    return key.number


def seal(keys: SecretKeys, place: str, secret: str, rng: random.Random) -> bytes:
    """The nonce and the ciphertext, sealed with `keys.current`. The nonce comes from
    `rng`, which at an entry point is the system's own source."""
    nonce = rng.randbytes(NONCE_BYTES)
    sealer = AESGCM(keys.current.key)
    return nonce + sealer.encrypt(nonce, secret.encode(), place.encode())


def unseal(keys: SecretKeys, place: str, sealed: bytes, sealed_with: int) -> str:
    for key in (keys.current, *keys.older):
        if key.number != sealed_with:
            continue
        nonce, box = sealed[:NONCE_BYTES], sealed[NONCE_BYTES:]
        try:
            return AESGCM(key.key).decrypt(nonce, box, place.encode()).decode()
        except InvalidTag:
            break
    raise CannotOpen(place, sealed_with)
