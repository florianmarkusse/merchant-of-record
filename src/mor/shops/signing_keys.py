"""The key pair our app signs its token requests with (docs/design-storefront.md §9,
`signed_key`). We make it ourselves, once per app: the private half is only ever in our
database, sealed, and the platform is given the public half."""

import msgspec
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from joserfc.jwk import RSAKey

from mor.ids import ShopSigningKeyId
from mor.shops.records import SigningKey


RSA_BITS = 4096  # Shopify refuses one under 3072


class PublicJwk(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    """The public half, as Shopify's Dev Dashboard takes it (its docs read
    27-Dec-2026)."""

    kty: str
    n: str
    e: str
    kid: str
    alg: str
    use: str


def new_signing_key(key_id: ShopSigningKeyId) -> SigningKey:
    """`key_id`: our own choice, another one for each key of an app."""
    private = rsa.generate_private_key(public_exponent=65537, key_size=RSA_BITS)
    pem = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return SigningKey(key_id, pem.decode())


def public_pem(key: SigningKey) -> str:
    private = serialization.load_pem_private_key(
        key.private_pem.encode(), password=None
    )
    pem = private.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return pem.decode()


def public_jwk(key: SigningKey) -> PublicJwk:
    public = RSAKey.import_key(public_pem(key)).as_dict(private=False)
    return PublicJwk(
        kty="RSA",
        n=str(public["n"]),
        e=str(public["e"]),
        kid=str(key.key_id),
        alg="RS256",
        use="sig",
    )
