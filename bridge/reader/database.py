"""Read-only SQLite operations shared by the inbox and destination checks."""

from contextlib import contextmanager
import os
import re
import sqlite3
import stat


_REQUIRED = {"service", "date", "is_from_me", "is_sent", "text", "item_type",
             "associated_message_type", "is_service_message", "is_system_message"}
_ZERO = {"item_type", "associated_message_type", "is_service_message", "is_system_message",
         "is_draft", "is_unsent", "is_retracted", "date_retracted", "date_unsent", "is_deleted",
         "is_spam", "is_corrupt", "is_audio_message", "is_emote", "is_empty", "is_auto_reply",
         "is_pending_satellite_send", "was_downgraded", "group_action_type", "message_action_type",
         "schedule_state", "schedule_type", "error"}
_EMAIL = re.compile(r"[a-zA-Z0-9_+.-]{1,64}@(?:[a-zA-Z0-9-]{1,63}\.)+[a-zA-Z]{2,63}")


def _columns(conn, name):
    # Only fixed internal names are used in PRAGMAs. Reject views, virtual
    # tables, generated columns and shadowed row IDs.
    table = conn.execute(f"PRAGMA main.table_list('{name}')").fetchone()
    if not table or table[2] != "table" or table[4] != 0:
        return set()
    cols = {row[1].lower(): row for row in conn.execute(f"PRAGMA main.table_xinfo('{name}')")}
    if any(row[6] != 0 for row in cols.values()):
        return set()
    if "rowid" in cols and (cols["rowid"][2].upper() != "INTEGER" or cols["rowid"][5] != 1
                           or any(row[5] > 1 for row in cols.values())):
        return set()
    return set(cols)


def _event_conditions(cols, *, sms=False):
    conditions = [
        "m.service COLLATE BINARY IN ('SMS','MMS')" if sms else "m.service COLLATE BINARY = 'iMessage'",
        "typeof(m.date) = 'integer' AND m.date > 0",
    ]
    conditions.extend(f"coalesce(m.{key}, 0) = 0" for key in sorted(_ZERO & cols))
    if "is_finished" in cols:
        conditions.append("m.is_finished = 1")
    if "associated_message_guid" in cols:
        conditions.append("coalesce(m.associated_message_guid, '') = ''")
    return conditions


def _join_table(conn, name, required):
    # Join tables on recent macOS releases can be WITHOUT ROWID.
    table = conn.execute(f"PRAGMA main.table_list('{name}')").fetchone()
    if not table or table[2] != "table":
        return False
    cols = conn.execute(f"PRAGMA main.table_xinfo('{name}')").fetchall()
    return all(row[6] == 0 for row in cols) and required <= {row[1].lower() for row in cols}


def _database_file_error(db):
    try:
        fd = os.open(db, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            meta = os.fstat(fd)
            if not stat.S_ISREG(meta.st_mode):
                return "database_not_regular"
            if meta.st_size == 0:
                return "database_empty"
        finally:
            os.close(fd)
    except PermissionError:
        return "database_access_denied"
    except FileNotFoundError:
        return "database_missing"
    except OSError:
        return "database_open_failed"
    return None


@contextmanager
def _snapshot(db):
    # Read the current WAL and keep all queries within one consistent snapshot.
    conn = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.25)
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("BEGIN")
        yield conn
    finally:
        conn.close()


def _read_only(db, operation):
    try:
        if not db.is_absolute() or not stat.S_ISREG(db.lstat().st_mode):
            return {"error": "database_not_regular"}
        with _snapshot(db) as conn:
            return operation(conn)
    except (OSError, sqlite3.Error, UnicodeError):
        return {"error": "read_failed"}


def status(db):
    """Check access and the inbox schema without selecting any user rows."""
    problem = _database_file_error(db)
    if problem:
        return {"error": problem}
    try:
        with _snapshot(db) as conn:
            if not (
                _REQUIRED | {"handle_id"} <= _columns(conn, "message")
                and {"guid", "chat_identifier", "style"} <= _columns(conn, "chat")
                and "id" in _columns(conn, "handle")
                and _join_table(conn, "chat_message_join", {"chat_id", "message_id"})
                and _join_table(conn, "chat_handle_join", {"chat_id", "handle_id"})
            ):
                return {"error": "database_schema_mismatch"}
    except sqlite3.Error as exc:
        code = getattr(exc, "sqlite_errorcode", 0) & 255
        if code in (sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_BUSY):
            return {"error": "database_busy"}
        if code in (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_PERM):
            return {"error": "sqlite_open_failed"}
        return {"error": "sqlite_metadata_failed"}
    return {"read_access": True}
