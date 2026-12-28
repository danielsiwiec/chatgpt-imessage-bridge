"""Metadata-only inbox projections and explicit, bounded local attachment reads."""

from base64 import b64encode
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
import time
import unicodedata

if __package__:
    from .database import _columns, _read_only, _REQUIRED
    from .display import clean_text
else:
    from database import _columns, _read_only, _REQUIRED
    from display import clean_text


_MAX_ID = 2**53 - 1
_MAX_FILES = 8
_MAX_BYTES = 8 * 1024 * 1024
_CHUNK = 786432
_UNAVAILABLE = {"error": "attachment_unavailable"}
_MIME = re.compile(r"[a-z0-9][a-z0-9.+_-]*/[a-z0-9][a-z0-9.+_-]*")
# Messages sometimes omits mime_type for outbound files. Use only
# known transfer-name suffixes, without asking Launch Services to open it.
_TYPES = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
    "gif": "image/gif", "webp": "image/webp", "heic": "image/heic", "heif": "image/heif",
    "txt": "text/plain", "csv": "text/csv", "vcf": "text/vcard", "pdf": "application/pdf",
    "mp3": "audio/mpeg", "m4a": "audio/mp4", "wav": "audio/wav", "mp4": "video/mp4",
    "mov": "video/quicktime",
}
_DATALESS = getattr(stat, "SF_DATALESS", 0x40000000)  # Darwin sys/stat.h
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def _metadata(aid, name, mime, size):
    # Never infer a display name by returning a database file path.
    if (not name or name != name.strip() or name.startswith(".") or len(name) > 128
            or any(c in "/\\:" or unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"}
                   for c in name) or clean_text(name) != name):
        name = "Attachment"
    mime = (mime or "").lower()
    if mime in ("", "application/octet-stream") and "." in name:
        mime = _TYPES.get(name.rsplit(".", 1)[-1].lower(), mime)
    if len(mime) > 100 or not _MIME.fullmatch(mime):
        mime = "application/octet-stream"
    if type(size) is not int or not 0 <= size <= _MAX_ID:
        size = 0  # A remote file may have no known size yet.
    return {"id": aid, "name": name, "mime_type": mime, "size": size}


class AttachmentIndex:
    """Restrict discovery and content lookup to the same indexed links."""

    def __init__(self, conn, join_table):
        self.conn = conn
        cols = _columns(conn, "attachment")
        self.exists = "0"
        if "filename" not in cols or not join_table(
                conn, "message_attachment_join", {"message_id", "attachment_id"}):
            return

        def field(key, limit):
            if key not in cols:
                return "NULL"
            return f"""CASE WHEN typeof(a.{key})='text'
                       AND length(CAST(a.{key} AS BLOB)) BETWEEN 1 AND {limit} THEN a.{key} END"""

        self.filename = field("filename", 4096)
        size = "a.total_bytes" if "total_bytes" in cols else "NULL"
        self.fields = f"a.ROWID, {field('transfer_name', 512)}, {field('mime_type', 100)}, {size}"
        self.links = f"""
            FROM main.message_attachment_join j
            JOIN main.attachment a ON a.ROWID=j.attachment_id
            WHERE typeof(j.message_id)='integer' AND typeof(j.attachment_id)='integer'
              AND a.ROWID BETWEEN 1 AND {_MAX_ID}"""
        for flag in ("hide_attachment", "is_deleted", "is_corrupt", "is_retracted", "is_spam"):
            if flag in cols:
                self.links += f" AND coalesce(a.{flag},0)=0"
        self.exists = f"EXISTS (SELECT 1 {self.links} AND j.message_id=m.ROWID)"

    def describe(self, mid):
        if self.exists == "0":
            return {}
        rows = self.conn.execute(f"""
            SELECT DISTINCT {self.fields} {self.links}
            AND j.message_id=? ORDER BY a.ROWID LIMIT ?
        """, (mid, _MAX_FILES + 1)).fetchall()
        if not rows:
            return {}
        result = {"attachments": [_metadata(*row) for row in rows[:_MAX_FILES]]}
        if len(rows) > _MAX_FILES:
            result["attachments_truncated"] = True
        return result

    def locate(self, mid, aid):
        if self.exists == "0":
            return None
        rows = self.conn.execute(f"""
            SELECT {self.fields}, {self.filename} {self.links}
            AND j.message_id=? AND j.attachment_id=? LIMIT 2
        """, (mid, aid)).fetchall()
        if len(rows) != 1 or not rows[0][-1]:
            return None
        return _metadata(*rows[0][:-1]), rows[0][-1]


def _local_bytes(db, filename, offset, length, expected_size):
    # The root is fixed by the enrolled reader, never by a tool argument.
    # Walk each component with a pinned directory descriptor. Do not
    # resolve paths, follow aliases, download placeholders or open a FIFO.
    if not db.is_absolute() or type(filename) is not str or not 1 <= len(filename) <= 4096:
        raise ValueError
    for root in ("~/Library/Messages/Attachments/", str(db.parent / "Attachments") + "/"):
        if filename.startswith(root):
            parts = filename[len(root):].split("/")
            break
    else:
        raise ValueError
    if len(parts) > 16 or any(p in ("", ".", "..") or "\x00" in p for p in parts):
        raise ValueError
    fd = os.open(db.parent, _DIRECTORY)
    try:
        for part in ["Attachments", *parts[:-1]]:
            child = os.open(part, _DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        leaf = parts[-1]
        entry = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
        if (not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1 or entry.st_uid != os.getuid()
                or getattr(entry, "st_flags", 0) & _DATALESS):
            raise ValueError
        file_fd = os.open(leaf, _FILE, dir_fd=fd)
    finally:
        os.close(fd)
    with os.fdopen(file_fd, "rb") as source:
        info = os.fstat(file_fd)
        if not os.path.samestat(entry, info) or info.st_nlink != 1 or getattr(info, "st_flags", 0) & _DATALESS:
            raise ValueError
        if info.st_size > _MAX_BYTES:
            raise OverflowError
        if (expected_size is not None and info.st_size != expected_size) or offset >= info.st_size:
            raise ValueError
        source.seek(offset)
        count = min(length, info.st_size - offset)
        data = source.read(count)
        after = os.fstat(file_fd)
        if (len(data) != count or after.st_size != info.st_size or after.st_mtime_ns != info.st_mtime_ns
                or after.st_ctime_ns != info.st_ctime_ns):
            raise ValueError
        return info.st_size, data


def attachment_sha256(db: Path, filename: str, expected_size: int | None = None) -> str | None:
    """Local send verification only. The digest never needs to leave the Mac."""
    try:
        _, data = _local_bytes(db, filename, 0, _MAX_BYTES, expected_size)
        return sha256(data).hexdigest()
    except (ValueError, OSError, OverflowError):
        return None


def attachment_chunk(db: Path, args: dict) -> dict:
    """Return one exact message attachment. No open-by-name or path interface."""
    if (type(args) is not dict or set(args) != {"service", "message_id", "attachment_id", "offset"}
            or args["service"] not in ("imessage", "sms")
            or any(type(args[k]) is not int or not 1 <= args[k] <= _MAX_ID
                   for k in ("message_id", "attachment_id"))
            or type(args["offset"]) is not int or not 0 <= args["offset"] < _MAX_BYTES
            or args["offset"] % _CHUNK):
        return {"error": "invalid_arguments"}

    def locate(conn):
        # Use the same service, event and send eligibility as the inbox.
        if __package__:
            from .inbox import _Store
        else:
            from inbox import _Store
        deadline = time.monotonic() + 1
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 5000)
        store = _Store(conn, sms=args["service"] == "sms")
        if not _REQUIRED <= store.cols:
            return None
        mid = args["message_id"]
        if not conn.execute(f"SELECT 1 FROM main.message m WHERE m.ROWID=? AND "
                            f"{' AND '.join(store.conditions())}", (mid,)).fetchone():
            return None
        return store.files.locate(mid, args["attachment_id"])

    try:
        found = _read_only(db, locate)
        if not isinstance(found, tuple):
            return _UNAVAILABLE
        meta, path = found
        if meta["size"] > _MAX_BYTES:
            return {"error": "attachment_too_large"}
        size, data = _local_bytes(db, path, args["offset"], _CHUNK, meta["size"] or None)
        return {"name": meta["name"], "mime_type": meta["mime_type"], "size": size,
                "offset": args["offset"], "data_base64": b64encode(data).decode("ascii")}
    except OverflowError:
        return {"error": "attachment_too_large"}
    except (ValueError, OSError):
        return _UNAVAILABLE
