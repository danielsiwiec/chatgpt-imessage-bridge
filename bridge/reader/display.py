"""Format Apple timestamps and redact common sensitive message patterns."""

from datetime import datetime, timezone
import re
import unicodedata

_SENSITIVE = re.compile(
    r"\b(?:otp|2fa|passcode|verification|security code|auth(?:entication)? code|"
    r"one.time|login code|kod|code|pin|confirmation number)\b", re.I
)
_SECRET = re.compile(
    r"(?:\b(?:password|passphrase|recovery key|secret key|api key|access token|bearer)\b"
    r"|-----BEGIN [^-]*PRIVATE KEY|\bsk-[A-Za-z0-9_-]{16,}|[?&](?:key|token|code|signature|access_token)=)", re.I
)
_EPOCH = 978307200


def stamp(raw):
    if type(raw) is not int or raw <= 0:
        raise ValueError
    # NSDate for old stores used seconds, modern Messages uses nanoseconds.
    scale = 10**9 if raw >= 10**16 else 10**6 if raw >= 10**13 else 1000 if raw >= 10**10 else 1
    return datetime.fromtimestamp(_EPOCH + raw // scale, timezone.utc).astimezone().isoformat(timespec="seconds")


def clean_text(value):
    return display_text(value)[0]


def display_text(value):
    """Return a display string and the reason it was withheld, if any."""
    value = value.replace("\ufffc", "").replace("\r\n", "\n").replace("\r", "\n")
    value = "".join(c for c in value if c in "\n\t\u200d" or unicodedata.category(c) not in ("Cc", "Cf", "Cs")).strip()
    if _SECRET.search(value) or (_SENSITIVE.search(value) and re.search(r"\d(?:[\s-]?\d){2}", value)):
        return "[sensitive message hidden]", "sensitive_redaction"
    if not value:
        return "[no displayable text]", "unsupported_content"
    return (value if len(value) <= 1500 else value[:1500] + "…"), None
