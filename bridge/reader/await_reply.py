"""Return the earliest page of incoming messages after one pinned conversation cursor."""

from pathlib import Path
import time

if __package__:
    from .inbox import _MAX_ID, _REQUIRED, _Store, _read_only, _render
else:
    from inbox import _MAX_ID, _REQUIRED, _Store, _read_only, _render


_MISSING = {"error": "anchor_not_found"}
_FAILED = {"error": "read_failed"}
_PAGE_SIZE = 20


def _valid(args):
    return (type(args) is dict and {"service", "wait_ms"} <= args.keys()
            and not args.keys() - {"service", "wait_ms", "chat_id", "after_id", "from_now"}
            and bool(args.keys() & {"chat_id", "after_id"})
            and ("from_now" not in args or
                 (args["from_now"] is True and "chat_id" in args and "after_id" not in args
                  and args["wait_ms"] == 0))
            and args["service"] in ("imessage", "sms")
            and type(args["wait_ms"]) is int and 0 <= args["wait_ms"] <= 5500
            and all(type(args[k]) is int and 1 <= args[k] <= _MAX_ID
                    for k in args.keys() & {"chat_id", "after_id"}))


def _anchor(store, mid, cid, *, from_now=False):
    # Apply the normal service, event and content checks inside SQLite.
    # Only IDs and a timestamp are needed. Never project the anchor body.
    visible, trim, _ = store.content_filter()
    if mid is not None:
        select = "m.ROWID=?"
        key = mid
    else:
        select = """m.ROWID IN (
            SELECT message_id FROM main.chat_message_join WHERE chat_id=?
            AND typeof(message_id)='integer' AND typeof(chat_id)='integer')"""
        if not from_now:
            select += " AND m.is_from_me=1"
        key = cid
    row = store.conn.execute(f"""
        SELECT m.ROWID, m.date FROM main.message m
        WHERE {select} AND {' AND '.join(store.conditions())} AND {visible}
        ORDER BY m.ROWID DESC LIMIT 1
    """, (key, trim)).fetchone()
    if not row:
        return None
    # Check *all* links, including dangling and invalid links. An ambiguous
    # newest row is never a reason to silently use an older conversation.
    links = store.conn.execute("""
        SELECT c.ROWID, typeof(j.message_id), typeof(j.chat_id)
        FROM main.chat_message_join j LEFT JOIN main.chat c ON c.ROWID=j.chat_id
        WHERE j.message_id=? LIMIT 2
    """, (row[0],)).fetchall()
    if len(links) != 1:
        return None
    chat, message_type, chat_type = links[0]
    if (message_type != "integer" or chat_type != "integer"
            or chat is None or not 1 <= chat <= _MAX_ID or (cid is not None and chat != cid)):
        return None
    return row[0], row[1], chat


def await_reply(db: Path, args: dict, resources: Path) -> dict:
    if not _valid(args):
        return {"error": "invalid_arguments"}
    stop = time.monotonic() + args["wait_ms"] / 1000
    pinned = None

    def snapshot(conn):
        # Never wait with an open transaction. Each probe sees a fresh WAL
        # snapshot and revalidates the cursor in that same snapshot.
        deadline = time.monotonic() + 0.5
        conn.execute("PRAGMA busy_timeout=50")
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 5000)
        store = _Store(conn, sms=args["service"] == "sms")
        if not _REQUIRED <= store.cols or not store.linked:
            return _FAILED
        anchor = _anchor(store, pinned[0] if pinned else args.get("after_id"), args.get("chat_id"),
                         from_now=args.get("from_now", False))
        if anchor is None or (pinned is not None and anchor != pinned):
            return _MISSING
        if args.get("from_now"):
            # Pin a chat even when no outgoing message exists. The first poll
            # begins after this exact row, including arrivals during setup.
            return anchor, [], False
        rows, more = store.messages("inbox_recent", {"chat_id": anchor[2], "direction": "received"},
                                    _PAGE_SIZE, deadline, after=anchor[0])
        if not rows and more:
            return _FAILED
        return anchor, rows, more

    try:
        while True:
            data = _read_only(db, snapshot)
            if isinstance(data, dict):
                return _MISSING if data == _MISSING else _FAILED
            pinned, rows, more = data
            if rows:
                # Resolve all senders in one batch after closing the database.
                # The inbox renderer also truncates at its UTF-8 byte budget.
                page = _render(rows, more, False, _PAGE_SIZE, None, resources)
                return {"anchor_id": pinned[0], **page}
            remaining = stop - time.monotonic()
            if remaining <= 0.015:
                return {"anchor_id": pinned[0], "messages": [], "truncated": False}
            time.sleep(min(0.2, remaining - 0.01))
    except Exception:
        return _FAILED
