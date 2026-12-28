"""Extract plain text from known Messages attributedBody typedstreams."""

from __future__ import annotations


# NSArchiver v4, little endian, system version 1000, new root object.
_HEADER = b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84"
_ATTRIBUTED = (
    b"\x84\x84\x12NSAttributedString\x00\x84\x84\x08NSObject\x00\x85"
    b"\x92\x84"  # First field is a new object.
)
_STRING = b"\x84\x84\x08NSString\x01"
# The extra root class shifts the reference to NSObject from 0x94 to 0x95.
# '+' introduces the NSString's length-prefixed UTF-8 bytes.
_PREFIXES = (
    _HEADER + _ATTRIBUTED + _STRING + b"\x94\x84\x01+",
    _HEADER + b"\x84\x84\x19NSMutableAttributedString\x00" + _ATTRIBUTED
    + b"\x84\x84\x0fNSMutableString\x01" + _STRING + b"\x95\x84\x01+",
)


def decode_body(data: bytes) -> str | None:
    """Read only the initial string object. Never unarchive or search attributes."""
    if type(data) is not bytes or len(data) > 64 * 1024:
        return None
    for prefix in _PREFIXES:
        if data.startswith(prefix):
            pos = len(prefix)
            break
    else:
        return None

    if pos >= len(data):
        return None
    size = data[pos]
    pos += 1
    # NSArchiver uses positive signed integers in the smallest fitting width.
    if size in (0x81, 0x82):
        width = 2 if size == 0x81 else 4
        if pos + width > len(data):
            return None
        size = int.from_bytes(data[pos:pos + width], "little", signed=True)
        if size < (128 if width == 2 else 32768):
            return None
        pos += width
    elif size > 127:
        return None

    end = pos + size
    if not size:
        return "" if data[end:] == b"\x86\x86" else None
    # String terminator, first attribute run type, and final object terminators.
    # The attributes themselves are opaque and never used as a text fallback.
    if (not data.startswith(b"\x86\x84\x02iI", end)
            or not data.endswith(b"\x86\x86")):
        return None
    try:
        return data[pos:end].decode("utf-8")
    except UnicodeDecodeError:
        return None
