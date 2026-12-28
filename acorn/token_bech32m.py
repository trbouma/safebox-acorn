"""Optional Acorn sharing envelope for Cashu V4. Not a NUT-26 request."""
import base64
import io
import re

import bech32
import cbor2

from acorn.models import TokenV4

MAX_TOKEN = 128 * 1024
HRP = "cashub"
PREFIX = HRP + "1"
# One padding-count word, the CBOR bytes in 5-bit groups and six checksum words.
MAX_SHARED = len(PREFIX) + 1 + ((MAX_TOKEN - 6) * 6 + 4) // 5 + 6
BECH32M = 0x2BC830A3


def _validate(raw: bytes) -> None:
    # Validate the envelope without reserializing the proofs or touching a mint.
    stream = io.BytesIO(raw)
    token = TokenV4.model_validate(cbor2.CBORDecoder(stream).decode())
    if stream.read(1) or not token.t or any(not group.p for group in token.t):
        raise ValueError


def _polymod(words):
    return bech32.bech32_polymod(bech32.bech32_hrp_expand(HRP) + words)


def cashub_to_bech32m(token: str) -> str:
    """Wrap an existing cashuB token, preserving even optional Base64 padding."""
    try:
        value = token.strip().removeprefix("cashu:")
        if len(value) > MAX_TOKEN or not re.fullmatch(r"cashuB[A-Za-z0-9_-]+={0,2}", value):
            raise ValueError
        data = value[6:]
        bare = data.rstrip("=")
        raw = base64.b64decode(bare + "=" * (-len(bare) % 4), altchars=b"-_", validate=True)
        canonical = base64.urlsafe_b64encode(raw).decode("ascii")
        if data not in (canonical, canonical.rstrip("=")):
            raise ValueError
        _validate(raw)
        words = [len(data) - len(bare)] + bech32.convertbits(raw, 8, 5)
        checksum = _polymod(words + [0] * 6) ^ BECH32M
        words.extend((checksum >> shift) & 31 for shift in range(25, -1, -5))
        return PREFIX + "".join(bech32.CHARSET[w] for w in words)
    except Exception:
        raise ValueError("Invalid cashuB token for sharing") from None


def bech32m_to_cashub(token: str) -> str:
    """Verify a single-case Acorn sharing string and recover its exact cashuB."""
    try:
        value = token.strip().removeprefix("cashu:")
        if not 14 < len(value) <= MAX_SHARED or not value.isascii():
            raise ValueError
        if value != value.lower() and value != value.upper():
            raise ValueError
        value = value.lower()
        if not value.startswith(PREFIX):
            raise ValueError
        words = [bech32.CHARSET.index(c) for c in value[len(PREFIX):]]
        if words[0] > 2 or _polymod(words) != BECH32M:
            raise ValueError
        data = bech32.convertbits(words[1:-6], 5, 8, pad=False)
        if not data or words[0] not in (0, -len(data) % 3):
            raise ValueError
        raw = bytes(data)
        result = "cashuB" + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") + "=" * words[0]
        if len(result) > MAX_TOKEN:
            raise ValueError
        _validate(raw)
        return result
    except Exception:
        raise ValueError("Invalid Cashu Bech32m sharing token") from None
