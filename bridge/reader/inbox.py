"""Bounded, read-only iMessage and SMS queries on the enrolled Mac.

Only a message's own service establishes eligibility, including in unified
threads. Raw handles live solely in the local query and Contacts pipeline.
"""
from pathlib import Path
import json
import re
import time
import unicodedata

if __package__:
    from .attachments import AttachmentIndex
    from .database import _columns, _EMAIL, _event_conditions, _join_table, _read_only, _REQUIRED
    from .display import display_text, stamp
    from .typed_body import decode_display_body
else:
    from attachments import AttachmentIndex
    from database import _columns, _EMAIL, _event_conditions, _join_table, _read_only, _REQUIRED
    from display import display_text, stamp
    from typed_body import decode_display_body


_FIELDS = {
    "inbox_recent": {"limit", "direction", "contact", "chat_id", "sms_address"},
    "inbox_conversations": {"limit", "direction"},
    "inbox_unread": {"chat_id", "limit"},
    "inbox_search": {"chat_id", "query", "limit"},
    "inbox_history": {"chat_id", "before_id", "limit"},
    "inbox_list": {"match", "limit"},
}
_SEARCH_SCAN = 2000
_EVENT_SCAN = 10000
_CHAT_SCAN = 250
_CONTACT_LIMIT = 10
_PREVIEW_LENGTH = 240
_MAX_ID = 2**53 - 1
_BAD_CATEGORIES = {"Cc", "Cf", "Cs", "Zl", "Zp"}
_FAILED = {"error": "read_failed"}
_SMS_ADDRESS = re.compile(r"[0-9]{4,6}|\+[1-9][0-9]{6,14}")


def _string(s, *, allow_joiner=False):
    return (type(s) is str and 1 <= len(s) <= 128 and s.strip()
            and not any(unicodedata.category(c) in _BAD_CATEGORIES
                        and not (allow_joiner and c == "\u200d") for c in s))


def _contact_query(value):
    if type(value) is not str or not 2 <= len(value) <= 128:
        return False
    run = longest = 0
    for char in value:
        if char.isalpha():
            run += 1
            longest = max(longest, run)
        elif char in " .-'’":
            run = 0
        elif not unicodedata.category(char).startswith("M"):
            return False
    return longest >= 2


def _valid(op, args):
    if (type(op) is not str or op not in _FIELDS or type(args) is not dict
            or args.keys() - _FIELDS[op] - {"service"} or (op == "inbox_history" and "chat_id" not in args)
            or len(args.keys() & {"contact", "chat_id", "sms_address"}) > 1
            or (op == "inbox_search" and "query" not in args)):
        return False
    for key, value in args.items():
        if key == "service":
            if type(value) is not str or value not in ("imessage", "sms"):
                return False
        elif key == "sms_address":
            if args.get("service") != "sms" or type(value) is not str or not _SMS_ADDRESS.fullmatch(value):
                return False
        elif key == "direction":
            if type(value) is not str or value not in ("received", "sent", "both"):
                return False
        elif key == "contact":
            if not _contact_query(value):
                return False
        elif key in ("match", "query"):
            if not _string(value, allow_joiner=True):
                return False
        elif type(value) is not int or not 1 <= value <= (20 if key == "limit" else _MAX_ID):
            return False
    return True


def _fold(text):
    return unicodedata.normalize("NFC", unicodedata.normalize("NFD", text).casefold())


def _message_text(raw, archive, encoding):
    # Never fall through to a second representation after redaction or
    # decoding failure. Placeholder-only text can accompany a real body.
    if raw:
        try:
            value, reason = display_text(raw.decode(encoding))
        except UnicodeDecodeError:
            return "[no displayable text]", "parse_error"
        if reason != "unsupported_content":
            return value, reason
    value, reason = decode_display_body(archive)
    return ("[no displayable text]", reason) if reason else display_text(value)


def _name(value):
    if (_string(value) and "@" not in value and sum(c.isdecimal() for c in value) < 3
            and not re.search(r"[+-];|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value)):
        return value.strip()


def _handle(raw, *, sms=False):
    if type(raw) is str and len(raw) <= 254 and (
            re.fullmatch(r"\+?[0-9]{7,15}", raw) or (sms and _SMS_ADDRESS.fullmatch(raw))
            or (not sms and _EMAIL.fullmatch(raw))):
        return raw


def _masked(handle):
    return "[email]" if "@" in handle else "…" + handle[-4:]


def _unresolved(reason, candidates=None):
    return {"messages": [], "truncated": reason == "incomplete",
            "resolution": reason, "candidates": candidates or []}


def _contact_names(query, resources):
    if __package__:
        from .inbox_names import contact_names
    else:
        from inbox_names import contact_names
    matches = contact_names(query, resources)
    if type(matches) is not dict or len(matches) > _CONTACT_LIMIT:
        raise ValueError
    names = {}
    for address, label in matches.items():
        name = _name(label)
        if (not name or not _handle(address) or address.lower() in names or
                ("@" not in address and not re.fullmatch(r"\+[1-9][0-9]{6,14}", address))):
            raise ValueError
        names[address.lower()] = name
    return names


class _Store:
    def __init__(self, conn, *, sms=False):
        self.conn = conn
        self.sms = sms
        self.cols = _columns(conn, "message")
        self.handles = "id" in _columns(conn, "handle")
        self.chat = _columns(conn, "chat")
        self.linked = bool(self.chat) and _join_table(conn, "chat_message_join", {"message_id", "chat_id"})
        self.members = self.handles and _join_table(conn, "chat_handle_join", {"chat_id", "handle_id"})
        self.files = AttachmentIndex(conn, _join_table)
        self.labels = {}

    def conditions(self):
        # Unary + keeps the full-range safety check from forcing a ROWID
        # scan and a temporary sort of every body instead of a date index.
        # A voice clip or an empty body can be a real attachment. Keep
        # excluding empty events without a verified file link.
        optional_body = {"is_empty", "is_audio_message"} & self.cols
        conditions = _event_conditions(self.cols - optional_body, sms=self.sms)
        if optional_body:
            empty = " AND ".join(f"coalesce(m.{key},0)=0" for key in sorted(optional_body))
            conditions.append(f"(({empty}) OR {self.files.exists})")
        return conditions + [
            f"+m.ROWID BETWEEN 1 AND {_MAX_ID}",
            "m.is_from_me IN (0,1) AND (m.is_from_me = 0 OR m.is_sent = 1)",
        ]

    def sender(self, handle_id):
        if self.handles and type(handle_id) is int and handle_id > 0:
            row = self.conn.execute("""
                SELECT id FROM main.handle WHERE ROWID = ? AND typeof(id) = 'text'
                AND length(CAST(id AS BLOB)) BETWEEN 1 AND 254
            """, (handle_id,)).fetchone()
            if row:
                return _handle(row[0], sms=self.sms)

    def chat_for(self, message_id):
        if not self.linked:
            return None
        rows = self.conn.execute(f"""
            SELECT DISTINCT c.ROWID FROM main.chat_message_join j
            JOIN main.chat c ON c.ROWID=j.chat_id WHERE j.message_id=?
              AND typeof(j.chat_id)='integer' AND typeof(j.message_id)='integer'
              AND c.ROWID BETWEEN 1 AND {_MAX_ID} LIMIT 2
        """, (message_id,)).fetchall()
        return rows[0][0] if len(rows) == 1 else None

    def label(self, chat_id):
        if chat_id not in self.labels:
            self.labels[chat_id] = self._label(chat_id)
        return self.labels[chat_id]

    def contact_chat(self, names):
        """Determine uniqueness from the whole address index, never a recent page.

        No message text is selected until the final direct chat is known.
        A matching name on a chat or an incoming group participant is insufficient.
        """
        if not self.linked or not self.handles or "handle_id" not in self.cols:
            return _unresolved("incomplete")
        slots = ",".join("?" for _ in names)
        lookups = []
        if "chat_identifier" in self.chat:
            lookups.append(f"""
                SELECT ROWID FROM main.chat
                WHERE typeof(chat_identifier)='text' AND chat_identifier COLLATE NOCASE IN ({slots})
            """)
        if self.members:
            lookups.append(f"""
                SELECT c.ROWID FROM main.handle h
                JOIN main.chat_handle_join j ON j.handle_id=h.ROWID
                JOIN main.chat c ON c.ROWID=j.chat_id
                WHERE typeof(h.id)='text' AND h.id COLLATE NOCASE IN ({slots})
            """)
        if not lookups:
            return _unresolved("incomplete")
        # Never infer a unique thread from an incomplete candidate scan. UNION
        # removes duplicates when both address indexes identify the same chat.
        query = " UNION ".join(lookups)
        rows = self.conn.execute(f"SELECT DISTINCT * FROM ({query}) ORDER BY 1 LIMIT ?",
                                 list(names) * len(lookups) + [_CHAT_SCAN + 1])
        events = f"""
            SELECT 1 FROM main.chat_message_join j
            JOIN main.message m ON m.ROWID=j.message_id
            WHERE j.chat_id=? AND typeof(j.chat_id)='integer' AND typeof(j.message_id)='integer'
              AND {' AND '.join(self.conditions())} LIMIT 1
        """
        candidates = []
        for i, (cid,) in enumerate(rows):
            if i == _CHAT_SCAN or not 1 <= cid <= _MAX_ID:
                return _unresolved("incomplete")
            _, group, peer = self.label(cid)
            if group is True or not self.conn.execute(events, (cid,)).fetchone():
                continue
            if group is not False or not peer or peer.lower() not in names:
                return _unresolved("incomplete")
            candidates.append({"id": cid, "name": names[peer.lower()], "peer": _masked(peer)})
            if len(candidates) > _CONTACT_LIMIT:
                return _unresolved("incomplete")
        if not candidates:
            return _unresolved("not_found")
        if len(candidates) > 1:
            return _unresolved("ambiguous", candidates)
        return candidates[0]["id"]

    def _label(self, chat_id):
        # Only the direction marker is relevant. Never project the chat GUID.
        marker = """CASE WHEN guid GLOB '*;+;*' THEN 1 WHEN guid GLOB '*;-;*' THEN 0 END""" \
            if "guid" in self.chat else "NULL"
        style = "style" if "style" in self.chat else "NULL"

        def field(key):
            if key not in self.chat:
                return "NULL"
            return f"CASE WHEN typeof({key})='text' AND length(CAST({key} AS BLOB))<=512 THEN {key} END"

        row = self.conn.execute(f"""
            SELECT {field('display_name')}, {field('chat_identifier')}, {marker}, {style}
            FROM main.chat WHERE ROWID=?
        """, (chat_id,)).fetchone()
        if not row:
            return None, None, None
        display, identifier, marker, style = row
        name, peer = _name(display), _handle(identifier, sms=self.sms)
        if marker == 1 or style == 43:
            return name, True, None
        direct = marker == 0 or style == 45
        if self.members:
            ids = self.conn.execute("""
                SELECT DISTINCT handle_id FROM main.chat_handle_join
                WHERE chat_id=? LIMIT 2
            """, (chat_id,)).fetchall()
            if len(ids) > 1:
                return name, None if direct else True, None
            if ids:
                member = self.sender(ids[0][0])
                if member and peer and member.lower() != peer.lower():
                    return name, False if direct else None, None
                if direct:
                    peer = peer or member
                elif member and peer:
                    direct = True
        return name, False if direct else None, peer if direct else None

    def chats(self, args, limit):
        if not self.linked:
            return _FAILED
        # Stop the metadata scan at either bound. No text or attributedBody
        # columns are used for the list, including for unified conversations.
        unread = "m.is_from_me=0 AND m.is_read=0" if "is_read" in self.cols else "NULL"
        rows = self.conn.execute(f"""
            SELECT c.ROWID, m.date, {unread} FROM main.message m
            JOIN main.chat_message_join j ON j.message_id=m.ROWID
            JOIN main.chat c ON c.ROWID=j.chat_id
            WHERE {' AND '.join(self.conditions())}
              AND typeof(j.chat_id)='integer' AND typeof(j.message_id)='integer'
              AND +c.ROWID BETWEEN 1 AND {_MAX_ID}
            ORDER BY m.date DESC, m.ROWID DESC LIMIT ?
        """, (_EVENT_SCAN + 1,))
        cap = _CHAT_SCAN if "match" in args else limit
        found = {}
        truncated = False
        for index, (chat_id, date, is_unread) in enumerate(rows):
            if index == _EVENT_SCAN or (chat_id not in found and len(found) == cap):
                truncated = True
                break
            if chat_id not in found:
                display, group, peer = self.label(chat_id)
                item = {"id": chat_id, "last_message_at": stamp(date)}
                if display:
                    item["name"] = display
                if group is not None:
                    item["is_group"] = group
                found[chat_id] = (item, None, peer)
            if is_unread:
                found[chat_id][0]["unread"] = True
        # Partial scans can't establish the absence of earlier unread items.
        if not truncated and "is_read" in self.cols:
            for item, _, _ in found.values():
                item.setdefault("unread", False)
        return list(found.values()), truncated

    def sms_status(self):
        # Report only what the synchronized Messages record establishes.
        # A successful send alone cannot establish carrier delivery.
        if not self.sms or "error" not in self.cols:
            return "NULL"
        delivered = "0"
        if "is_delivered" in self.cols:
            delivered = "typeof(m.is_delivered)='integer' AND m.is_delivered=1"
        elif "date_delivered" in self.cols:
            delivered = "typeof(m.date_delivered)='integer' AND m.date_delivered>0"
        return f"""CASE WHEN typeof(m.error)='integer' AND m.error=0
                          AND typeof(m.is_sent)='integer' AND m.is_sent=1
                     THEN CASE WHEN {delivered} THEN 'delivered' ELSE 'sent' END END"""

    def content_filter(self):
        """Use the same visible-content predicate for an inbox row and its cursor."""
        plain = """typeof(m.text)='text' AND length(CAST(m.text AS BLOB)) BETWEEN 1 AND 65536
                   AND length(trim(m.text, ?))>0"""
        trim = " \r\n\t\v\f\u00a0\u200b\ufffc"
        body = "NULL"
        encoded = "0"
        if "attributedbody" in self.cols:
            trim_codes = ",".join(str(ord(c)) for c in trim)
            encoded = f"""(m.text IS NULL OR (typeof(m.text)='text'
                         AND length(CAST(m.text AS BLOB))<=65536
                         AND length(trim(m.text, char({trim_codes})))=0))
                         AND typeof(m.attributedBody)='blob'
                         AND length(m.attributedBody) BETWEEN 1 AND 65536"""
            body = f"CASE WHEN {encoded} THEN m.attributedBody END"
            if "cache_has_attachments" in self.cols:
                encoded += " AND coalesce(m.cache_has_attachments,0)=0"
        return f"(({plain}) OR ({encoded}) OR {self.files.exists})", trim, body

    def messages(self, op, args, limit, deadline, names=None, *, after=None):
        conditions = self.conditions()
        params = []
        grouped = op == "inbox_conversations"
        if grouped and not self.linked:
            return _FAILED
        # Direction is independent of read state. Apply it before ordering and
        # limiting so any number of newer replies can precede the last receipt.
        unscoped_recent = op == "inbox_recent" and not args.keys() & {"contact", "chat_id", "sms_address"}
        direction = args.get("direction", "received" if unscoped_recent else "both")
        if direction != "both":
            conditions.append("m.is_from_me=?")
            params.append(0 if direction == "received" else 1)
        chat_id = args.get("chat_id")
        if names is not None or "sms_address" in args:
            chat_id = self.contact_chat(names if names is not None else {args["sms_address"]: "SMS"})
            if isinstance(chat_id, dict):
                return chat_id
            _, _, address = self.label(chat_id)
            # A thread link alone cannot establish the incoming sender.
            # Check the exact selected peer before applying the requested limit.
            # Messages may omit the outgoing handle. If it records a peer on
            # an SMS, it must agree with the direct thread used for the lookup.
            mine = "m.is_from_me=1 AND coalesce(m.handle_id,0)=0" if self.sms else "m.is_from_me=1"
            conditions.append(f"""(({mine}) OR (
                typeof(m.handle_id)='integer' AND m.handle_id>0 AND m.handle_id IN (
                    SELECT h.ROWID FROM main.handle h
                    WHERE typeof(h.id)='text' AND h.id COLLATE NOCASE=?)))""")
            params.append(address)
        if chat_id is not None:
            if not self.linked:
                return _FAILED
            if after is not None:
                # A newly inserted reply can have an earlier display date.
                # Both the seek predicate and ordering must use the same row key.
                conditions.append("""m.ROWID>? AND EXISTS (
                    SELECT 1 FROM main.chat_message_join j
                    WHERE j.message_id=m.ROWID AND j.chat_id=?
                    AND typeof(j.message_id)='integer' AND typeof(j.chat_id)='integer')""")
                params.append(after)
            else:
                conditions.append("""m.ROWID IN (
                    SELECT j.message_id FROM main.chat_message_join j
                    JOIN main.chat c ON c.ROWID=j.chat_id WHERE j.chat_id=?
                    AND typeof(j.message_id)='integer' AND typeof(j.chat_id)='integer')""")
            params.append(chat_id)
            if op == "inbox_recent":
                conditions.append("""NOT EXISTS (
                    SELECT 1 FROM main.chat_message_join other WHERE other.message_id=m.ROWID
                    AND (typeof(other.chat_id)!='integer' OR other.chat_id!=?))""")
                params.append(chat_id)
        if "before_id" in args:
            # A cursor from another chat cannot silently reset pagination.
            cursor = self.conn.execute(f"""
                SELECT m.date FROM main.message m WHERE m.ROWID=?
                AND {' AND '.join(conditions)}
            """, [args["before_id"], *params]).fetchone()
            if not cursor:
                return {"error": "invalid_arguments"}
            conditions.append("(m.date,m.ROWID) < (?,?)")
            params.extend([cursor[0], args["before_id"]])
        if op == "inbox_unread":
            if "is_read" not in self.cols:
                return _FAILED
            conditions.append("m.is_from_me=0 AND m.is_read=0")

        visible, trim, body = self.content_filter()
        conditions.append(visible)
        params.append(trim)
        # Decode bytes per row so one invalid TEXT value cannot discard a page.
        encoding = self.conn.execute("PRAGMA main.encoding").fetchone()[0]
        raw = """CASE WHEN typeof(m.text)='text' AND length(CAST(m.text AS BLOB)) BETWEEN 1 AND 65536
                 THEN CAST(m.text AS BLOB) END"""
        read = "m.is_read" if "is_read" in self.cols else "NULL"
        source = "CASE WHEN m.is_from_me=0 THEN m.handle_id END" if "handle_id" in self.cols else "NULL"
        query = _fold(args["query"]) if op == "inbox_search" else None
        cap = _EVENT_SCAN if grouped else _SEARCH_SCAN if query else limit
        fields = f"m.ROWID, m.is_from_me, m.date, {raw}, {body}, {read}, {source}, {self.sms_status()}"
        # Check eligibility in SQLite, then fetch a body only for the winning
        # message in each conversation, inside the same read-only transaction.
        order = "m.ROWID ASC" if after is not None else "m.date DESC, m.ROWID DESC"
        ids_only = grouped or after is not None
        rows = self.conn.execute(f"""
            SELECT {'m.ROWID' if ids_only else fields}
            FROM main.message m WHERE {' AND '.join(conditions)}
            ORDER BY {order} LIMIT ?
        """, [*params, cap + 1])
        items = []
        seen = set()
        for index, row in enumerate(rows):
            if index == cap or time.monotonic() >= deadline:
                return items, True
            if grouped:
                # Group by a single verified chat link. Neither a shared
                # participant nor a matching name identifies a conversation.
                cid = self.chat_for(row[0])
                if cid is None or cid in seen:
                    continue
                seen.add(cid)
            if len(items) == limit:
                return items, True
            if ids_only:
                row = self.conn.execute(
                    f"SELECT {fields} FROM main.message m WHERE m.ROWID=?", row
                ).fetchone()
            mid, mine, date, raw, encoded, read_flag, handle_id, send_status = row
            text, reason = _message_text(raw, encoded, encoding)
            if query and (reason or query not in _fold(text)):
                continue
            sender = self.sender(handle_id) if not mine else None
            item = {"id": mid, "from_me": bool(mine), "sent_at": stamp(date), "text": text}
            item.update(self.files.describe(mid))
            if "attachments" in item and reason in ("unsupported_content", "parse_error"):
                item["text"] = "[Attachment]"
            elif reason:
                item["text_status"] = reason
            if self.sms:
                item["service"] = "sms"
                if mine:
                    item["send_status"] = send_status or "unknown"
            if not mine and read_flag in (0, 1):
                item["unread"] = read_flag == 0
            if not grouped:
                cid = chat_id or self.chat_for(mid)
            peer = None
            if cid:
                display, group, peer = self.label(cid)
                if names is not None:
                    display = names[peer.lower()]
                if sender and peer and sender.lower() != peer.lower():
                    peer = None
                if grouped:
                    # Detect sensitive text before shortening the preview.
                    if len(text) > _PREVIEW_LENGTH:
                        item["text"] = text[:_PREVIEW_LENGTH - 1] + "…"
                    item = {"id": cid, "last_message_at": item["sent_at"], "preview": item}
                    if group is not None:
                        item["is_group"] = group
                    # A read or outgoing preview cannot rule out older unread texts.
                    if item["preview"].get("unread"):
                        item["unread"] = True
                else:
                    item["chat_id"] = cid
                if display:
                    item["name" if grouped else "chat_name"] = display
            items.append((item, sender, peer))
        return items, False


def _resolve(handles, resources, match):
    if __package__:
        from .inbox_names import resolve
    else:
        from inbox_names import resolve
    return resolve(handles, resources, match=match)


def _render(rows, truncated, listing, limit, match, resources, known_names=None):
    unique = {}
    for _, sender, peer in rows:
        for address in (sender, peer):
            if address and _handle(address) and len(unique) < 20:
                unique.setdefault(address.lower(), address)
    if match and (_handle(match) or _SMS_ADDRESS.fullmatch(match)):
        # Exact handle filters need no name search, including when the
        # requested thread falls outside the first twenty distinct chats.
        unique = {peer.lower():peer for _, _, peer in rows if _handle(peer) and peer.lower() == match.lower()}
        name_query = None
    else:
        name_query = match
    if known_names is not None:
        names, matching = known_names, set()
    else:
        names, matching = _resolve(list(unique.values()), resources, name_query) if unique else ({}, set())
    matching = {handle.lower() for handle in matching}
    labels = {}
    for handle, label in names.items():
        key = handle.lower()
        labels[key] = None if key in labels else _name(label)
    key = "chats" if listing else "messages"
    result = []
    budget = 30 * 1024 - 64
    for item, sender, peer in rows:
        if match and not (
            _fold(match) in _fold(item.get("name", "")) or
            (peer and (peer.lower() == match.lower() or peer.lower() in matching))
        ):
            continue
        if sender:
            message = item.get("preview", item)
            message["sender"] = _masked(sender)
            if labels.get(sender.lower()):
                message["sender_name"] = labels[sender.lower()]
        if peer:
            item["peer"] = _masked(peer)
            if labels.get(peer.lower()):
                item.setdefault("name" if listing else "chat_name", labels[peer.lower()])
        budget -= len(json.dumps(item, ensure_ascii=False).encode("utf-8")) + 2
        if len(result) == limit or budget < 0:
            truncated = True
            break
        result.append(item)
    return {key: result, "truncated": truncated}


def inbox(db: Path, op: str, args: dict, resources: Path) -> dict:
    if not _valid(op, args):
        return {"error": "invalid_arguments"}
    listing = op in ("inbox_list", "inbox_conversations")
    recent_default = 5 if args.keys() & {"contact", "chat_id", "sms_address"} else 1
    limit = args.get("limit", {"inbox_recent": recent_default, "inbox_conversations": 5}.get(op, 10))
    names = None
    if "contact" in args:
        # Resolve once, before the SQLite transaction. No broad fallback on
        # lookup failure, unavailable Contacts or an incomplete address set.
        try:
            names = _contact_names(args["contact"], resources)
            if args.get("service") == "sms":
                names = {addr: name for addr, name in names.items() if _SMS_ADDRESS.fullmatch(addr)}
        except Exception:
            return _unresolved("incomplete")
        if not names:
            return _unresolved("not_found")
    deadline = time.monotonic() + 1.75

    def run(conn):
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10000)
        store = _Store(conn, sms=args.get("service") == "sms")
        if not _REQUIRED <= store.cols:
            return _FAILED
        if op == "inbox_list":
            return store.chats(args, limit)
        return store.messages(op, args, limit, deadline, names)

    try:
        data = _read_only(db, run)
        if isinstance(data, dict):
            if (names is not None or "sms_address" in args) and "resolution" in data:
                return data
            return data if data.get("error") == "invalid_arguments" else _FAILED
        # SQLite is closed before any additional Contacts lookup.
        return _render(*data, listing, limit, args.get("match"), resources, names)
    except Exception:
        return _FAILED
