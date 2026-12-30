"""Local destination snapshots for explicit review. Never reads message bodies.

Return only to the signed process. A snapshot is not authorization to send.
The caller must compare it with Messages' live account and participants,
then repeat both checks immediately before an approved submission.
"""
from pathlib import Path
import re
import time

if __package__:
    from .inbox import _SMS_ADDRESS, _contact_query, _Store
    from . import inbox_names
    from .inbox_names import _handle
    from .database import _columns, _join_table, _read_only, _REQUIRED
else:
    from inbox import _SMS_ADDRESS, _contact_query, _Store
    import inbox_names
    from inbox_names import _handle
    from database import _columns, _join_table, _read_only, _REQUIRED


def _history(store, chat_id, peer):
    # Service belongs to the event in a unified conversation. For SMS an
    # outgoing event may omit its handle. Any supplied handle must match.
    # Never project text, attachments, attributedBody or a message GUID.
    if not store.linked or not _REQUIRED.union({"handle_id"}) <= store.cols:
        raise ValueError
    mine = "m.is_from_me=1 AND coalesce(m.handle_id,0)=0" if store.sms else "m.is_from_me=1"
    return store.conn.execute(f"""
        SELECT 1 FROM main.chat_message_join j
        JOIN main.message m ON m.ROWID=j.message_id
        WHERE j.chat_id=? AND typeof(j.chat_id)='integer' AND typeof(j.message_id)='integer'
          AND {' AND '.join(store.conditions())}
          AND (({mine}) OR EXISTS (
            SELECT 1 FROM main.handle h WHERE typeof(m.handle_id)='integer'
            AND m.handle_id>0 AND h.ROWID=m.handle_id AND h.id COLLATE BINARY=?))
          AND NOT EXISTS (SELECT 1 FROM main.chat_message_join other
            WHERE other.message_id=m.ROWID AND
                  (typeof(other.chat_id)!='integer' OR other.chat_id!=j.chat_id))
        LIMIT 1
    """, (chat_id, peer)).fetchone() is not None


def _snapshot(conn, chat_id, *, names=None, sms=False):
    deadline = time.monotonic() + 1.5
    conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10000)
    store = _Store(conn, sms=sms)
    if names is not None:
        if not _REQUIRED <= store.cols or not store.members or "chat_identifier" not in store.chat:
            raise ValueError
        # Use the same complete one-to-one address index as recent_messages.
        # A recent page, a title or a shared group cannot select a recipient.
        selection = store.contact_chat(names)
        if isinstance(selection, dict):
            if selection.get("resolution") == "not_found":
                return {"no_thread": True}
            if selection.get("resolution") == "ambiguous":
                return selection
            raise ValueError
        chat_id = selection
    chat = _columns(conn, "chat")
    handles = _columns(conn, "handle")
    if (not {"guid", "chat_identifier", "style", "service_name"} <= chat
            or not {"id", "service"} <= handles
            or not _join_table(conn, "chat_handle_join", {"chat_id", "handle_id"})):
        raise ValueError

    # Require independent agreement between the service, style, identifier,
    # GUID and complete membership. SMS and unified rows also require
    # service-specific message history. Resolve their address on the live account.
    inactive = {"is_deleted", "is_filtered", "is_blackholed", "is_archived",
                "is_inactive", "is_left", "is_spam", "is_read_only"}
    active = "".join(f" AND {flag}=0" for flag in sorted(inactive & chat))
    row = conn.execute(f"""
        SELECT guid, chat_identifier, style FROM main.chat
        WHERE ROWID=? AND (service_name COLLATE BINARY=?
                           OR (style=45 AND guid GLOB 'any;-;*'))
          AND typeof(style)='integer' AND style IN (43,45)
          AND typeof(guid)='text' AND length(CAST(guid AS BLOB)) BETWEEN 1 AND 265
          AND typeof(chat_identifier)='text'
          AND length(CAST(chat_identifier AS BLOB)) BETWEEN 1 AND 254 {active}
    """, (chat_id, "SMS" if sms else "iMessage")).fetchone()
    if not row:
        raise ValueError
    guid, identifier, style = row
    unified = guid == "any;-;" + identifier
    if sms:
        if (style != 45 or not _SMS_ADDRESS.fullmatch(identifier)
                or (not unified and guid != "SMS;-;" + identifier)):
            raise ValueError
    elif style == 45:
        if not _handle(identifier) or (not unified and guid != "iMessage;-;" + identifier):
            raise ValueError
    elif names is not None or not re.fullmatch(r"chat[0-9]{1,128}", identifier) or guid != "iMessage;+;" + identifier:
        raise ValueError
    if conn.execute("""
        SELECT 1 FROM main.chat WHERE guid COLLATE NOCASE=? AND ROWID!=? LIMIT 1
    """, (guid, chat_id)).fetchone():
        raise ValueError

    # Do not drop dangling joins or invalid members and then present a
    # deceptively smaller group for approval. Every row must be verified.
    link_columns = {column[1].lower() for column in conn.execute("PRAGMA main.table_xinfo('chat_handle_join')")}
    member_flags = inactive | {"is_removed"}
    live_member = "".join(f" AND h.{flag}=0" for flag in sorted(member_flags & handles))
    live_member += "".join(f" AND j.{flag}=0" for flag in sorted(member_flags & link_columns))
    services = ("any", "SMS", "RCS", "iMessage") if unified else ("SMS" if sms else "iMessage",)
    slots = ",".join("?" for _ in services)
    members = conn.execute(f"""
        SELECT CASE WHEN typeof(j.chat_id)='integer' AND typeof(j.handle_id)='integer'
                     AND j.handle_id>0 AND h.service COLLATE BINARY IN ({slots})
                     AND typeof(h.id)='text' AND length(CAST(h.id AS BLOB)) BETWEEN 1 AND 254
                     {live_member}
                    THEN h.id END
        FROM main.chat_handle_join j LEFT JOIN main.handle h ON h.ROWID=j.handle_id
        WHERE j.chat_id=? LIMIT 21
    """, (*services, chat_id))
    participants = [address for address, in members]
    if sms:
        # Keep the exact string, including a short code's leading zeros. Do
        # not infer a number from a label, a group member or a masked hint.
        if participants != [identifier] or not _history(store, chat_id, identifier):
            raise ValueError
        return {"address": identifier, "thread_id": chat_id, "thread_guid": guid}
    if (not 1 <= len(participants) <= 20 or not all(map(_handle, participants))
            or len({address.lower() for address in participants}) != len(participants)
            or (style == 45 and participants != [identifier])
            or (style == 43 and len(participants) < 2)):
        raise ValueError
    if names is not None or unified:
        if names is not None and identifier.lower() not in names:
            raise ValueError
        if not _history(store, chat_id, identifier):
            raise ValueError
        # Resolve the exact peer on the live iMessage account. Keep both
        # source identifiers local so a new thread invalidates a pending draft.
        return {"participants": [identifier], "guid": "",
                "thread_id": chat_id, "thread_guid": guid}
    return {"participants": sorted(participants), "guid": guid}


def _named_route(db, query, resources):
    candidates = inbox_names.contact_names(query, resources, thread_candidates=True)
    if not candidates:
        return {"error": "recipient_not_found"}
    result = _read_only(db, lambda conn: _snapshot(conn, None, names=candidates))
    if result.get("resolution") == "ambiguous":
        return result
    if "thread_id" in result:
        # Only the selected address has to reverse-resolve. An unrelated
        # secondary email cannot invalidate an established phone conversation.
        peer, = result["participants"]
        exact = inbox_names._batch([peer], resources, None)
        name = candidates[peer.lower()]
        if exact != ({peer: name}, set()):
            raise ValueError
        return {**result, "confirmation_name": name}
    if result != {"no_thread": True}:
        raise ValueError
    # Only a complete negative lookup permits the stricter new-recipient path.
    if len(candidates) != 1:
        return {"error": "ambiguous_recipient"}
    names = inbox_names.contact_names(query, resources, sending=True)
    if len(names) != 1:
        return {"error": "ambiguous_recipient"}
    address, = names
    if not _handle(address) or candidates != {address.lower(): names[address]}:
        raise ValueError
    return {"participants": [address], "guid": "", "confirmation_name": names[address]}


def route(db: Path, args: dict, resources: Path) -> dict:
    """Resolve one selector. Never choose among multiple names or addresses."""
    if type(args) is not dict or len(args) != 1:
        return {"error": "invalid_arguments"}
    try:
        if "recipient" in args and _handle(args["recipient"]):
            return {"participants": [args["recipient"]], "guid": ""}
        if "contact" in args and _contact_query(args["contact"]):
            return _named_route(db, args["contact"], resources)
        sms = "sms_chat_id" in args
        chat_id = args.get("sms_chat_id" if sms else "chat_id")
        if type(chat_id) is int and 1 <= chat_id < 2**53:
            result = _read_only(db, lambda conn: _snapshot(conn, chat_id, sms=sms))
            if "error" in result:
                return {"error": "unverified_route"}
            return result
        return {"error": "invalid_arguments"}
    except Exception:
        # Contact exceptions, handles and schema errors must remain private.
        return {"error": "unverified_route"}
