"""A made-up signing key of our app at the fake platform, always the same: a new one per
process would differ between a fuzzer's two replays (docs/design-replay.md). It opens
nothing anywhere."""

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from mor.ids import ShopSigningKeyId
from mor.shops.records import SigningKey


PUBLIC_EXPONENT = 65_537
P = int(
    "c07ee6e22da25511c4a6584d6c37e2286b4b1816c1bcadd7fb6cafc25e2d4a62"
    "b40e1f6502e0fe43ea7401c4435437f3edde624fb579d552aa459c0a330bcfd7"
    "3c31797624e3897f23eaefbba2986465f6093d909c71bc33ddef1e1eb536f428"
    "f3e6ddbb0d0dbab5609789fe7047751935395a59d1abd7885f771656eaaf5e5d",
    16,
)
Q = int(
    "be39ffa979f0f769095a61b38d105b1327c458098c012ca518a32e2ffb4c00a5"
    "a2e55f4074c28e7de98babe42ac8774913bbd3d4c5d686d0b6f3e6d6ab0b1bb9"
    "6f3f503bb9af44b8fd8705d9c1ce57643513ddb020555cd3972e545152a80589"
    "880c97bbded9b8fe8f5f0f321ec790fdd55f17fc375a1a4711619ca04f66d489",
    16,
)


def made_up_key() -> SigningKey:
    d = rsa.rsa_recover_private_exponent(PUBLIC_EXPONENT, P, Q)
    private = rsa.RSAPrivateNumbers(
        p=P,
        q=Q,
        d=d,
        dmp1=rsa.rsa_crt_dmp1(d, P),
        dmq1=rsa.rsa_crt_dmq1(d, Q),
        iqmp=rsa.rsa_crt_iqmp(P, Q),
        public_numbers=rsa.RSAPublicNumbers(PUBLIC_EXPONENT, P * Q),
    ).private_key()
    pem = private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return SigningKey(ShopSigningKeyId("test-key"), pem.decode())
