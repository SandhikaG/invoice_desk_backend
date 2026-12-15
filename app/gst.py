"""GSTIN helpers: format, checksum and state code."""
import re

_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")

STATES = {
    "27": "Maharashtra",
    "29": "Karnataka",
    "33": "Tamil Nadu",
    "36": "Telangana",
    "07": "Delhi",
}


def checksum_char(first14: str) -> str:
    total = 0
    for i, ch in enumerate(first14):
        val = _CHARS.index(ch)
        prod = val * (2 if i % 2 else 1)
        total += prod // 36 + prod % 36
    return _CHARS[(36 - total % 36) % 36]


def make_gstin(state: str, pan: str, entity: str = "1") -> str:
    base = f"{state}{pan}{entity}Z"
    return base + checksum_char(base)


def validate(gstin: str) -> tuple[bool, str]:
    """Returns (ok, reason)."""
    if not gstin:
        return False, "GSTIN missing"
    g = gstin.strip().upper()
    if not GSTIN_RE.match(g):
        return False, f"GSTIN {g} is not in the 15-character GST format"
    if checksum_char(g[:14]) != g[14]:
        return False, f"GSTIN {g} fails the checksum (likely a typo or a fake number)"
    return True, "valid"


def state_of(gstin: str) -> str:
    return (gstin or "")[:2]


def state_name(code: str) -> str:
    return STATES.get(code, f"state {code}")
