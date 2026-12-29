"""Synthetic NSArchiver fixtures only. No Messages database or Apple APIs."""

import unittest

from bridge.reader.typed_body import decode_body, decode_display_body


# Wire layouts checked against synthetic NSAttributedString and
# NSMutableAttributedString archives. Keep them independent of the parser.
_IMMUTABLE = (
    b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x12NSAttributedString\x00"
    b"\x84\x84\x08NSObject\x00\x85\x92\x84\x84\x84\x08NSString\x01\x94\x84\x01+"
)
_MUTABLE = (
    b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x19NSMutableAttributedString\x00"
    b"\x84\x84\x12NSAttributedString\x00\x84\x84\x08NSObject\x00\x85\x92\x84"
    b"\x84\x84\x0fNSMutableString\x01\x84\x84\x08NSString\x01\x95\x84\x01+"
)
_END = b"\x86\x84\x02iI\x01\x03\x92\x84\x84\x84\x0cNSDictionary\x00\x94\x84\x01i\x00\x86\x86"
_SAMPLE = _IMMUTABLE + b"\x03abc" + _END


def _integer(value):
    if value < 128:
        return bytes([value])
    if value < 32768:
        return b"\x81" + value.to_bytes(2, "little")
    return b"\x82" + value.to_bytes(4, "little")


def _archive(text, mutable=False):
    prefix = _MUTABLE if mutable else _IMMUTABLE
    payload = text.encode()
    if not payload:
        return prefix + b"\x00\x86\x86"
    units = len(text.encode("utf-16-le")) // 2
    suffix = _END[:6] + _integer(units) + _END[7:]
    if mutable:
        suffix = suffix.replace(b"\x00\x94\x84", b"\x00\x95\x84")
    return prefix + _integer(len(payload)) + payload + suffix


def _styled_archive(text, mutable=False):
    # NSArchiver fixtures produced with a single tag on UTF-16 range (3, 3).
    # The remaining text returns to the initial style by reference.
    suffix = (b"\x99\x02\x03\x92\x84\x9a\x9b\x01\x92\x84\x98\x98\x06custom\x86"
              b"\x92\x84\x98\x98\x03tag\x86\x86\x99\x01" if mutable else
              b"\x97\x02\x03\x92\x84\x98\x99\x01\x92\x84\x96\x96\x06custom\x86"
              b"\x92\x84\x96\x96\x03tag\x86\x86\x97\x01")
    first = _END[:-1].replace(b"\x00\x94\x84", b"\x00\x95\x84") if mutable else _END[:-1]
    payload = text.encode()
    units = len(text.encode("utf-16-le")) // 2
    return ((_MUTABLE if mutable else _IMMUTABLE) + _integer(len(payload)) + payload
            + first + suffix + _integer(units - 6) + b"\x86")


class TypedBodyTests(unittest.TestCase):
    def test_exact_text(self):
        self.assertEqual(decode_body(_SAMPLE), "abc")
        for mutable in (False, True):
            for text in ("", "abc", " test 🎉 café\n", "a\ufffcb", "e\u0301", "a\x00b"):
                with self.subTest(mutable=mutable, text=text):
                    self.assertEqual(decode_body(_archive(text, mutable)), text)

    def test_lengths_count_bytes(self):
        for n in (1, 127, 128, 255, 256, 32767, 32768):
            with self.subTest(n=n):
                self.assertEqual(decode_body(_archive("a" * n)), "a" * n)
        self.assertEqual(decode_body(_archive("🎉" * 32)), "🎉" * 32)

    def test_trailing_reused_style(self):
        for mutable in (False, True):
            for text in ("0123456789", "abc 😄 https://example.invalid/", "a" * 150):
                archive = _styled_archive(text, mutable)
                self.assertEqual(decode_display_body(archive), (text, None))
                self.assertIsNone(decode_body(archive[:-1]))
                self.assertIsNone(decode_body(archive + b"extra"))
                self.assertIsNone(decode_body(archive[:-4] + b"\x01\x02\x03\x86"))
                self.assertIsNone(decode_body(archive[:-4] + b"\x97\x01\x00\x86"))

    def test_unsupported_or_malformed_body(self):
        self.assertEqual(decode_display_body(_SAMPLE[:-1]), (None, "parse_error"))
        for item in (None, b"unknown format", b"junk" + _SAMPLE):
            self.assertEqual(decode_display_body(item), (None, "unsupported_content"))

    def test_archive_cap(self):
        size = 65536 - (len(_archive("a" * 32768)) - 32768)
        self.assertEqual(len(_archive("a" * size)), 65536)
        self.assertEqual(decode_body(_archive("a" * size)), "a" * size)
        self.assertIsNone(decode_body(_archive("a" * (size + 1))))

    def test_every_truncation(self):
        for fixture in (_SAMPLE, _archive("é" * 70, mutable=True)):
            for length in range(len(fixture)):
                with self.subTest(length=length):
                    self.assertIsNone(decode_body(fixture[:length]))

    def test_reject_malformed_or_unknown_bodies(self):
        for bad in (
            None, "", b"", 123, bytearray(_SAMPLE), b"junk" + _SAMPLE, _SAMPLE + b"junk",
            _SAMPLE.replace(b"NSString", b"NSStrung"), _SAMPLE.replace(b"\x94", b"\x95"),
            _SAMPLE.replace(b"iI", b"iX"), _SAMPLE.replace(b"abc", b"a\xffc"),
            _SAMPLE.replace(b"abc", b"abc!"), _SAMPLE.replace(b"abc\x86", b"abc\x85"),
            _IMMUTABLE + b"\x00abc" + _END, _IMMUTABLE + b"\x82\xff\xff\xff\x7f" + _END,
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(decode_body(bad))

    def test_reject_noncanonical_lengths(self):
        for bad in (b"\x80", b"\x83", b"\xff", b"\x81\x03\x00", b"\x82\x03\x00\x00\x00",
                    b"\x81\xff\xff", b"\x82\xff\xff\xff\xff"):
            with self.subTest(length=bad):
                self.assertIsNone(decode_body(_IMMUTABLE + bad + b"abc" + _END))

    def test_never_search_for_later_strings(self):
        # A one-entry attribute dictionary with NSString key and value.
        archive = (_SAMPLE[:-3] + b"\x01\x92\x84\x96\x96\x0aannotation\x86"
                   b"\x92\x84\x96\x96\x08metadata\x86\x86\x86")
        self.assertEqual(decode_body(archive), "abc")
        self.assertIsNone(decode_body(archive.replace(b"abc", b"\xffbc")))


if __name__ == "__main__":
    unittest.main()
