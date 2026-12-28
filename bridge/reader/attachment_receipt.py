"""Verify a single file send against a fresh Messages record and its local bytes."""

import os
from pathlib import Path
import re
import stat
import time
import unicodedata

if __package__:
    from .attachments import attachment_sha256
    from .inbox_names import _handle
    from . import sms_receipt as evidence
else:
    from attachments import attachment_sha256
    from inbox_names import _handle
    import sms_receipt as evidence


_BEFORE = {"service", "address"}
_AFTER = _BEFORE | {"since_ms", "store", "watermark", "file_name", "size", "sha256", "wait_ms"}
_GROUP = re.compile(r"iMessage;\+;chat[0-9]{1,128}")
_STAGE = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_MAX_ID = 2**53 - 1


def _destination(args):
    address = args.get("address")
    if type(address) is not str or len(address) > 254:
        return False
    if args.get("service") == "sms":
        return bool(evidence._ADDRESS.fullmatch(address))
    return args.get("service") == "imessage" and (_handle(address) or _GROUP.fullmatch(address))


def _valid(args):
    name = args["file_name"]
    return (_destination(args)
            and ("stage_id" not in args or (type(args["stage_id"]) is str and _STAGE.fullmatch(args["stage_id"])))
            and type(name) is str and 1 <= len(name.encode("utf-8")) <= 255 and name not in (".", "..")
            and not any(c in "/\\:" or unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in name)
            and all(type(args[k]) is str and evidence._HEX.fullmatch(args[k]) for k in ("sha256", "store"))
            and type(args["size"]) is int and 1 <= args["size"] <= 8 * 1024**2
            and type(args["wait_ms"]) is int and 0 <= args["wait_ms"] <= 4000
            and type(args["watermark"]) is int and 0 <= args["watermark"] < _MAX_ID
            and type(args["since_ms"]) is int and 0 <= evidence._now() - args["since_ms"] <= 900_000)


def _file_schema(conn):
    cols = evidence._columns(conn, "attachment")
    if (not {"filename", "total_bytes"} <= cols or not evidence._join_table(
            conn, "message_attachment_join", {"message_id", "attachment_id"})):
        raise ValueError
    return cols


def _baseline(conn, store):
    result = evidence._baseline(conn, store)
    _file_schema(conn)
    if result["watermark"] >= _MAX_ID:
        raise ValueError
    return result


def _route(args):
    address = args["address"]
    if _GROUP.fullmatch(address):
        return """
            c.style=43 AND c.guid COLLATE BINARY=:address
            AND c.chat_identifier COLLATE BINARY=:identifier
            AND NOT EXISTS (SELECT 1 FROM main.chat other
                            WHERE other.ROWID<>c.ROWID AND other.guid COLLATE NOCASE=:address)
        """, {"identifier": address.split(";")[-1]}

    # A linked direct chat must agree with every available peer signal.
    # A unified GUID is valid only with a matching service on this message.
    services = ("SMS", "MMS") if args["service"] == "sms" else ("iMessage", "iMessage")
    return """
        c.style=45 AND c.chat_identifier COLLATE BINARY=:address
        AND c.guid COLLATE BINARY IN (:unified, :guid, :alternate)
        AND (m.handle_id IS NULL OR (typeof(m.handle_id)='integer' AND
             (m.handle_id=0 OR EXISTS (SELECT 1 FROM main.handle h
              WHERE h.ROWID=m.handle_id AND h.ROWID>0 AND h.id COLLATE BINARY=:address))))
        AND NOT EXISTS (
            SELECT 1 FROM main.chat_handle_join p LEFT JOIN main.handle h ON p.handle_id=h.ROWID
            WHERE p.chat_id=c.ROWID AND (typeof(p.handle_id)!='integer' OR p.handle_id<=0
                  OR typeof(h.id)!='text' OR h.id COLLATE BINARY<>:address))
    """, {"unified": "any;-;" + address, "guid": services[0] + ";-;" + address,
          "alternate": services[1] + ";-;" + address}


def _candidate(conn, args, deadline):
    columns = evidence._schema(conn, deadline)
    files = _file_schema(conn)
    where, params = _route(args)
    params.update(address=args["address"], watermark=args["watermark"])
    service = "IN ('SMS','MMS')" if args["service"] == "sms" else "='iMessage'"
    checks = [f"coalesce(m.{key},0)=0" for key in sorted(columns & (evidence._ZERO - {"error", "is_empty", "is_audio_message"}))]
    if "associated_message_guid" in columns:
        checks.append("coalesce(m.associated_message_guid,'')=''")
    for key in sorted(files & {"is_deleted", "is_sticker", "is_corrupt", "is_hidden",
                               "hide_attachment", "is_retracted", "is_spam"}):
        checks.append(f"coalesce(a.{key},0)=0")
    delivered = "m.is_delivered" if "is_delivered" in columns else "NULL"
    name = "a.transfer_name" if "transfer_name" in files else "NULL"
    # Start at the pre-send row to bound each poll. Never select message
    # bodies or look up a file by an arbitrary caller-provided path.
    rows = conn.execute(f"""
        SELECT m.ROWID, m.date, m.error, m.is_finished, m.is_sent, {delivered},
               a.ROWID, a.filename, a.total_bytes, {name}
        FROM main.message m
        CROSS JOIN main.chat_message_join j ON j.message_id=m.ROWID
        CROSS JOIN main.chat c ON c.ROWID=j.chat_id
        CROSS JOIN main.message_attachment_join l ON l.message_id=m.ROWID
        CROSS JOIN main.attachment a ON a.ROWID=l.attachment_id
        WHERE m.ROWID>:watermark AND typeof(m.is_from_me)='integer' AND m.is_from_me=1
          AND m.service COLLATE BINARY {service}
          AND typeof(j.message_id)='integer' AND typeof(j.chat_id)='integer'
          AND typeof(l.message_id)='integer' AND typeof(l.attachment_id)='integer'
          AND c.ROWID>0 AND typeof(c.style)='integer' AND {where}
          AND (SELECT count(*) FROM main.chat_message_join x WHERE x.message_id=m.ROWID)=1
          AND (SELECT count(*) FROM main.message_attachment_join x WHERE x.message_id=m.ROWID)=1
          AND typeof(a.filename)='text' AND length(CAST(a.filename AS BLOB)) BETWEEN 1 AND 4096
          AND {' AND '.join(checks)}
        LIMIT 2
    """, params).fetchall()
    if len(rows) > 1:
        return {"status": "unverified"}
    if not rows:
        return {}
    mid, date, error, finished, sent, delivered, aid, filename, size, transfer_name = rows[0]
    if not (1 <= mid <= _MAX_ID and 1 <= aid <= _MAX_ID and evidence._fresh(date, args["since_ms"])
            and type(size) is int and size == args["size"]
            and unicodedata.normalize("NFC", transfer_name or Path(filename).name) == args["file_name"]
            and all(type(k) is int for k in (error, finished, sent))
            and finished in (0, 1) and sent in (0, 1)):
        return {}
    if sent and finished and not error:
        status = {"status": "sent", "message_id": mid, "attachment_id": aid}
    elif error and not sent and delivered in (None, 0):
        status = {"status": "failed"}
    else:
        return {}
    return {"outcome": status, "filename": filename}


def _copied(db, filename, stage_id):
    # Called only after a successful, no-symlink, exact file read. Compare
    # directory identities as well as spelling on case-insensitive volumes.
    root = db.parent / "Attachments"
    for prefix in ("~/Library/Messages/Attachments/", str(root) + "/"):
        if filename.startswith(prefix):
            parts = filename[len(prefix):].split("/")
            break
    else:
        return False
    if len(parts) < 2 or parts[0].casefold() == stage_id:
        return False
    try:
        stage = (root / stage_id).lstat()
        actual = (root / parts[0]).lstat()
        return (stat.S_ISDIR(stage.st_mode) and stat.S_ISDIR(actual.st_mode)
                and not os.path.samestat(stage, actual))
    except OSError:
        return False


def attachment_receipt(db: Path, args: dict) -> dict:
    """Only a matching file in a single new chat record can establish success."""
    baseline = type(args) is dict and set(args) == _BEFORE
    unknown = {"error": "unavailable"} if baseline else {"status": "unverified"}
    try:
        if baseline and _destination(args):
            store = evidence._store(db)
            result = evidence._read_only(db, lambda conn: _baseline(conn, store))
            if "error" not in result and evidence._store(db) == store:
                return result
        if type(args) is not dict or set(args) - {"stage_id"} != _AFTER or not _valid(args):
            return unknown
        stop = time.monotonic() + args["wait_ms"] / 1000
        deadline = max(stop, time.monotonic() + 0.2)
        while evidence._store(db) == args["store"]:
            row = evidence._read_only(db, lambda conn: _candidate(conn, args, deadline))
            if "error" in row or "status" in row:
                return unknown
            # Release each WAL snapshot before opening the validated file.
            if ("outcome" in row and attachment_sha256(db, row["filename"], args["size"]) == args["sha256"]
                    and evidence._store(db) == args["store"]):
                outcome = row["outcome"]
                if (outcome["status"] == "sent" and "stage_id" in args
                        and _copied(db, row["filename"], args["stage_id"])):
                    outcome["copied"] = True  # Local cleanup signal only.
                return outcome
            remaining = stop - time.monotonic()
            if remaining <= 0.020:
                break
            time.sleep(min(remaining - 0.015, 0.12))
    except Exception:
        pass
    return unknown
