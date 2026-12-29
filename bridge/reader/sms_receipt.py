"""Read-only evidence for one SMS submission. No outgoing text leaves SQLite's reader."""

from hashlib import sha256
from pathlib import Path
import re
import time

if __package__:
    from .database import _columns, _join_table, _read_only, _REQUIRED, _ZERO
    from .typed_body import decode_body
else:
    from database import _columns, _join_table, _read_only, _REQUIRED, _ZERO
    from typed_body import decode_body


_ADDRESS = re.compile(r"[0-9]{4,6}|\+[1-9][0-9]{6,14}")
_HEX = re.compile(r"[0-9a-f]{64}")
_AFTER = {"address", "since_ms", "watermark", "store", "sha256", "wait_ms"}
_MAX_ID = 2**53 - 1
_SCAN_LIMIT = 16
_EPOCH_MS = 978307200000


def _now():
    return time.time_ns() // 1_000_000


def _store(db):
    # The same path can point to a different database after a replacement.
    info = db.lstat()
    return sha256(f"{info.st_dev}:{info.st_ino}".encode()).hexdigest()


def _schema(conn, deadline):
    conn.execute("PRAGMA busy_timeout=0")
    conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    columns = _columns(conn, "message")
    if not (
        _REQUIRED | {"handle_id", "is_finished", "error"} <= columns
        and {"guid", "chat_identifier", "style"} <= _columns(conn, "chat")
        and "id" in _columns(conn, "handle")
        and _join_table(conn, "chat_handle_join", {"chat_id", "handle_id"})
        and _join_table(conn, "chat_message_join", {"chat_id", "message_id"})
    ):
        raise ValueError
    return columns


def _baseline(conn, store):
    _schema(conn, time.monotonic() + 0.5)
    high = conn.execute("SELECT coalesce(max(ROWID),0) FROM main.message").fetchone()[0]
    if type(high) is not int or not 0 <= high < 2**63 - 1:
        raise ValueError
    return {"watermark": high, "since_ms": _now(), "store": store}


def _fresh(date, since_ms):
    # Apple's epoch, using the same unit boundaries as inbox timestamps.
    if type(date) is not int or date <= 0:
        return False
    unit = (10**9 if date < 10**10 else 10**6 if date < 10**13
            else 1000 if date < 10**16 else 1)
    return ((since_ms - _EPOCH_MS) * 10**6 // unit <= date
            <= (_now() - _EPOCH_MS + 1) * 10**6 // unit)


def _candidate(conn, args, deadline):
    cols = _schema(conn, deadline)
    # Accept a direct SMS or unified conversation. Every available address
    # must agree, including any explicit outgoing handle. Require one chat
    # link and refuse attachments, reactions, drafts and service events.
    checks = [f"coalesce(m.{key},0)=0" for key in sorted(
        cols & ((_ZERO - {"error"}) | {"cache_has_attachments"}))]
    if "associated_message_guid" in cols:
        checks.append("coalesce(m.associated_message_guid,'')=''")
    if "subject" in cols:
        checks.append("coalesce(m.subject,'')=''")
    delivered = "m.is_delivered" if "is_delivered" in cols else "NULL"
    addr = args["address"]
    guids = [s + ";-;" + addr for s in ("any", "SMS", "iMessage", "RCS")]
    # Start at the watermark even when the query planner prefers scanning
    # every chat link. On a large inbox the common empty poll is one seek.
    rows = conn.execute(f"""
        WITH peers(id) AS (
            SELECT ROWID FROM main.handle WHERE ROWID>0 AND typeof(id)='text'
                AND id COLLATE BINARY=?
        )
        SELECT m.ROWID, m.date, m.service, m.error, m.is_finished, m.is_sent, {delivered},
               c.guid COLLATE BINARY IN (?,?) OR c.guid IS NULL OR c.guid=''
        FROM main.message m
        CROSS JOIN main.chat_message_join j ON j.message_id=m.ROWID
        CROSS JOIN main.chat c ON c.ROWID=j.chat_id
        WHERE m.ROWID>? AND m.ROWID<=? AND typeof(m.is_from_me)='integer' AND m.is_from_me=1
          AND typeof(j.message_id)='integer' AND typeof(j.chat_id)='integer'
          AND c.ROWID>0 AND c.style=45 AND typeof(c.style)='integer'
          AND (c.chat_identifier IS NULL OR c.chat_identifier='' OR c.chat_identifier COLLATE BINARY=?)
          AND (c.guid IS NULL OR c.guid='' OR c.guid COLLATE BINARY IN (?,?,?,?))
          AND (c.chat_identifier COLLATE BINARY=? OR c.guid COLLATE BINARY IN (?,?,?,?)
               OR EXISTS (SELECT 1 FROM main.chat_handle_join h WHERE h.chat_id=c.ROWID
                          AND h.handle_id IN (SELECT id FROM peers)))
          AND NOT EXISTS (SELECT 1 FROM main.chat_handle_join h WHERE h.chat_id=c.ROWID
                          AND (typeof(h.handle_id)!='integer' OR h.handle_id NOT IN (SELECT id FROM peers)))
          AND (m.handle_id IS NULL OR (typeof(m.handle_id)='integer' AND
               (m.handle_id=0 OR m.handle_id IN (SELECT id FROM peers))))
          AND (SELECT count(*) FROM main.chat_message_join x WHERE x.message_id=m.ROWID)=1
          AND {' AND '.join(checks)}
        LIMIT ?
    """, [addr, *guids[:2], args["watermark"], args.get("through_id", _MAX_ID)]
         + [addr, *guids] * 2 + [_SCAN_LIMIT + 1]).fetchall()
    result = {"status": "unverified", "count": len(rows)}
    if len(rows) > _SCAN_LIMIT:
        return result
    # A delayed check can see other outgoing messages to the same address.
    # Discard only rows that can be ruled out. A pending or undecodable
    # second candidate prevents confirmation even if one row already matches.
    selected = None
    for row in rows:
        if not _fresh(row[1], args["since_ms"]):
            continue
        proof = _evidence(conn, cols, row, args["sha256"])
        if len(rows) > 1 and proof["finished"] and (
                proof["match"] is False or proof["service"] in ("imessage", "rcs")):
            continue
        if selected is not None:
            return result
        selected = proof
    return selected or {"status": "unverified", "count": 0}


def _evidence(conn, cols, row, digest):
    mid, _, service, error, finished, sent, delivered_flag, sms_chat = row
    result = {"status": "unverified", "count": 1}
    encoded = "NULL"
    if "attributedbody" in cols:
        encoded = """CASE WHEN (text IS NULL OR text='') AND typeof(attributedBody)='blob'
                          AND length(attributedBody) BETWEEN 1 AND 65536 THEN attributedBody END"""
    raw, archive = conn.execute(f"""
        SELECT CASE WHEN typeof(text)='text' AND length(CAST(text AS BLOB)) BETWEEN 1 AND 65536
                    THEN text END, {encoded} FROM main.message WHERE ROWID=?
    """, (mid,)).fetchone()
    body = raw or decode_body(archive)
    match = sha256(body.encode("utf-8")).hexdigest() == digest if body else None

    def flag(value):
        return bool(value) if type(value) is int and value in (0, 1) else None

    result.update(service={"SMS": "sms", "iMessage": "imessage", "RCS": "rcs"}.get(service, "other"),
                  error_code=error if type(error) is int and -(2**31) <= error < 2**31 else None,
                  finished=flag(finished), sent=flag(sent), delivered=flag(delivered_flag), match=match)
    if match and service == "SMS" and sms_chat and result["error_code"] is not None:
        if not error and result["finished"] and result["sent"]:
            result.update(status="sent", message_id=mid)
        elif error and result["finished"] and result["sent"] is False and not result["delivered"]:
            result["status"] = "failed"
    return result


def _valid_address(args):
    return (type(args) is dict and type(args.get("address")) is str
            and _ADDRESS.fullmatch(args["address"]))


def observe(db: Path, args: dict) -> dict:
    """Local diagnostics only. Poll fresh snapshots without keeping a WAL read lock."""
    unknown = {"status": "unverified"}
    try:
        if (not _valid_address(args) or set(args) not in (_AFTER, _AFTER | {"through_id"})
                or any(type(args[k]) is not str or not _HEX.fullmatch(args[k]) for k in ("store", "sha256"))
                or type(args["since_ms"]) is not int or not 0 <= _now() - args["since_ms"] <= 900_000
                or type(args["wait_ms"]) is not int or not 0 <= args["wait_ms"] <= 4000
                or type(args["watermark"]) is not int or not 0 <= args["watermark"] < _MAX_ID
                or ("through_id" in args and (type(args["through_id"]) is not int
                    or not args["watermark"] < args["through_id"] <= _MAX_ID))):
            return unknown
        stop = time.monotonic() + args["wait_ms"] / 1000
        # Allow a single bounded read even for a non-polling status check.
        deadline = max(stop, time.monotonic() + 0.2)
        while True:
            if _store(db) != args["store"]:
                return unknown
            result = _read_only(db, lambda conn: _candidate(conn, args, deadline))
            if _store(db) != args["store"] or "error" in result:
                return unknown
            remaining = stop - time.monotonic()
            if remaining <= 0.020 or result["status"] != "unverified" or result["count"] > 1:
                return result
            time.sleep(min(remaining - 0.015, 0.12))
    except Exception:
        return unknown


def sms_receipt(db: Path, args: dict) -> dict:
    """Capture the pre-send watermark or return only the validated outcome."""
    if type(args) is dict and set(args) == {"address"}:
        try:
            if _valid_address(args):
                store = _store(db)
                result = _read_only(db, lambda conn: _baseline(conn, store))
                if "error" not in result and result["watermark"] < _MAX_ID and store == _store(db):
                    return result
        except Exception:
            pass
        return {"error": "unavailable"}
    result = observe(db, args)
    if result["status"] == "sent":
        return {"status": "sent", "message_id": result["message_id"]}
    return {"status": result["status"]}
