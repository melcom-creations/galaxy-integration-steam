import secrets
from typing import NamedTuple


class SteamPublicKey(NamedTuple):
    """The one-time RSA key that Steam issues to encrypt a password for a single login."""
    modulus: int
    exponent: int
    timestamp: int

    def encrypt(self, message: bytes) -> bytes:
        """Encrypt with RSAES-PKCS1-v1_5 (RFC 8017, section 7.2.1), the scheme that Steam expects."""
        size = (self.modulus.bit_length() + 7) // 8
        padding_length = size - len(message) - 3
        if padding_length < 8:
            raise ValueError("Message is too long for this RSA key")
        padding = bytes(secrets.choice(range(1, 256)) for _ in range(padding_length))
        block = b"\x00\x02" + padding + b"\x00" + message
        return pow(int.from_bytes(block, "big"), self.exponent, self.modulus).to_bytes(size, "big")
