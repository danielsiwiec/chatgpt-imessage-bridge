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


def _integer(data, pos):
    """Read one nonnegative typedstream integer and advance the cursor."""
    if pos >= len(data):
        raise ValueError
    size = data[pos]
    pos += 1
    # NSArchiver uses positive signed integers in the smallest fitting width.
    if size in (0x81, 0x82):
        width = 2 if size == 0x81 else 4
        if pos + width > len(data):
            raise ValueError
        size = int.from_bytes(data[pos:pos + width], "little", signed=True)
        if size < (128 if width == 2 else 32768):
            raise ValueError
        pos += width
    elif size > 127:
        raise ValueError
    return size, pos


def _reused_style(data, pos, marker, units):
    # A link or other span in the middle can leave the final run referring
    # to a previous style. In that case only the outer object ends here.
    # Inspect just the fixed-width possibilities for the final iI value,
    # never searching attribute values for strings.
    if data[-1] != 0x86:
        return False
    for width in (2, 4, 6, 8, 10):
        start = len(data) - width - 2
        if start <= pos or data[start] != marker:
            continue
        try:
            style, cursor = _integer(data, start + 1)
            length, cursor = _integer(data, cursor)
        except ValueError:
            continue
        if cursor == len(data) - 1 and 0 < style < units and 0 < length < units:
            return True
    return False


def decode_body(data: bytes) -> str | None:
    """Read only the initial string object. Never unarchive or search attributes."""
    if type(data) is not bytes or len(data) > 64 * 1024:
        return None
    for prefix, marker in zip(_PREFIXES, (0x97, 0x99)):
        if data.startswith(prefix):
            break
    else:
        return None
    try:
        size, pos = _integer(data, len(prefix))
    except ValueError:
        return None

    end = pos + size
    if not size:
        return "" if data[end:] == b"\x86\x86" else None
    if not data.startswith(b"\x86\x84\x02iI", end):
        return None
    try:
        text = data[pos:end].decode("utf-8")
    except UnicodeDecodeError:
        return None
    if data.endswith(b"\x86\x86") or _reused_style(data, end + 5, marker, len(text.encode("utf-16-le")) // 2):
        return text
    return None


def decode_display_body(data: bytes) -> tuple[str | None, str | None]:
    """Classify excluded formats separately from damaged supported archives."""
    if type(data) is not bytes or not data.startswith(b"\x04\x0bstreamtyped"):
        return None, "unsupported_content"
    text = decode_body(data)
    return (text, None) if text is not None else (None, "parse_error")
