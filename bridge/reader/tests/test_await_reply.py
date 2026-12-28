"""Read-only reply checks against synthetic conversations and mock contact names."""

from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from bridge.reader.await_reply import await_reply
from bridge.reader.tests.test_typed_body import _archive


class AwaitReplyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.resources = Path(tmp.name)
        self.db = self.resources / "fixture.db"
        self.conn = sqlite3.connect(self.db, timeout=0, isolation_level=None)
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
            CREATE TABLE message(ROWID INTEGER PRIMARY KEY, date INTEGER,
                service TEXT COLLATE NOCASE DEFAULT 'iMessage', is_from_me INTEGER DEFAULT 0,
                is_read INTEGER DEFAULT 0, is_sent INTEGER DEFAULT 0, is_finished INTEGER DEFAULT 1,
                text TEXT DEFAULT 'received', attributedBody BLOB, handle_id INTEGER DEFAULT 1,
                is_system_message INTEGER DEFAULT 0, is_service_message INTEGER DEFAULT 0,
                item_type INTEGER DEFAULT 0, associated_message_type INTEGER DEFAULT 0,
                associated_message_guid TEXT, is_deleted INTEGER DEFAULT 0,
                is_draft INTEGER DEFAULT 0, error INTEGER DEFAULT 0,
                cache_has_attachments INTEGER DEFAULT 0);
            CREATE TABLE chat(ROWID INTEGER PRIMARY KEY, guid TEXT, style INTEGER, chat_identifier TEXT);
            INSERT INTO chat VALUES (1,'any;-;+12025550123',45,'+12025550123'),(2,'any;+;group',43,NULL);
            CREATE TABLE handle(ROWID INTEGER PRIMARY KEY, id TEXT);
            INSERT INTO handle VALUES (1,'+12025550123');
            CREATE TABLE chat_message_join(chat_id INTEGER, message_id INTEGER);
            CREATE TABLE attachment(ROWID INTEGER PRIMARY KEY, filename TEXT, transfer_name TEXT,
                mime_type TEXT, total_bytes INTEGER);
            CREATE TABLE message_attachment_join(message_id INTEGER, attachment_id INTEGER);
        """)
        self.lookup = self.enterContext(patch("bridge.reader.inbox._resolve",
            return_value=({"+12025550123": "Alex Example"}, set())))

    def add(self, mid, chat=1, **fields):
        fields.setdefault("date", mid)
        self.conn.execute(f"INSERT INTO message(ROWID,{','.join(fields)}) VALUES"
                          f"(?,{','.join('?' for _ in fields)})", (mid, *fields.values()))
        if chat:
            self.conn.execute("INSERT INTO chat_message_join VALUES (?,?)", (chat, mid))

    def sent(self, mid, **fields):
        self.add(mid, is_from_me=1, is_sent=1, text="outgoing", **fields)

    def wait(self, **args):
        return await_reply(self.db, {"service": "imessage", "wait_ms": 0, **args}, self.resources)

    def test_first_reply_excludes_backfill_reactions_cross_chat_and_outgoing(self):
        self.add(1, date=999)
        self.sent(2, date=9)
        self.add(3, date=8)
        self.add(4, date=9, associated_message_type=2000)
        self.add(5, date=9, service="SMS")
        self.add(6, date=9, chat=2)
        self.add(7, date=9)
        self.conn.execute("INSERT INTO chat_message_join VALUES (2,7)")
        self.add(8, date=9, text=None, attributedBody=_archive("first"))
        self.sent(9)
        self.add(10, text="second")
        before = self.db.read_bytes()
        result = self.wait(after_id=2)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["anchor_id"], 2)
        self.assertEqual(len(result["messages"]), 1)
        row = result["messages"][0]
        self.assertEqual((row["id"], row["chat_id"], row["text"], row["sender_name"]),
                         (8, 1, "first", "Alex Example"))
        self.assertFalse(row["from_me"])
        self.assertTrue(row["unread"])
        self.assertEqual(before, self.db.read_bytes())
        self.assertNotIn("outgoing", str(result))
        self.assertNotIn("second", str(result))
        self.assertNotIn("+12025550123", str(result))
        self.assertEqual(self.wait(after_id=8, chat_id=1)["messages"][0]["id"], 10)
        self.assertEqual(self.wait(chat_id=1)["anchor_id"], 9)

    def test_pin_before_sleep_refresh_and_resolve_only_once(self):
        self.sent(1)
        self.sent(2, error=5)
        self.add(3, is_from_me=1, is_sent=0)
        self.sent(4, service="SMS")
        self.sent(5, chat=2)
        self.assertEqual(self.wait(chat_id=1), {"anchor_id": 1, "messages": [], "truncated": False})
        self.lookup.assert_not_called()

        def arrive(delay):
            self.assertTrue(0 < delay <= 0.2)
            # These commits require the reader to release its transaction.
            self.add(6, text="verification code 123456")
            self.sent(7)

        with patch("bridge.reader.await_reply.time.sleep", side_effect=arrive) as sleep:
            result = self.wait(chat_id=1, wait_ms=1200)
        sleep.assert_called_once()
        self.lookup.assert_called_once()
        self.assertEqual(result["anchor_id"], 1)
        self.assertEqual(result["messages"][0]["id"], 6)
        self.assertEqual(result["messages"][0]["text"], "[sensitive message hidden]")
        self.assertFalse(result["truncated"])

    def test_revalidate_pinned_chat_between_snapshots(self):
        self.sent(1)

        def move(_):
            self.conn.execute("UPDATE chat_message_join SET chat_id=2 WHERE message_id=1")
            self.add(2, chat=2)

        with patch("bridge.reader.await_reply.time.sleep", side_effect=move):
            self.assertEqual(self.wait(after_id=1, wait_ms=1000), {"error": "anchor_not_found"})
        self.lookup.assert_not_called()

    def test_sms_reply_with_attachment_group_and_service_separation(self):
        self.sent(1, chat=2, service="SMS")
        self.add(2, chat=2, service="RCS")
        self.add(3, chat=2)
        self.add(4, chat=2, service="MMS", text=None, cache_has_attachments=1)
        self.conn.execute("INSERT INTO attachment VALUES (9,NULL,'picture.png','image/png',100)")
        self.conn.execute("INSERT INTO message_attachment_join VALUES (4,9)")
        self.assertEqual(self.wait(after_id=1), {"error": "anchor_not_found"})
        result = self.wait(service="sms", chat_id=2)
        self.assertEqual(result["anchor_id"], 1)
        row = result["messages"][0]
        self.assertEqual((row["id"], row["service"], row["text"]), (4, "sms", "[Attachment]"))
        self.assertEqual(row["attachments"][0]["id"], 9)
        self.assertEqual(row["sender_name"], "Alex Example")

    def test_reject_invalid_missing_or_ambiguous_anchor(self):
        self.add(1)
        self.assertEqual(self.wait(chat_id=1), {"error": "anchor_not_found"})
        self.sent(2, chat=None)
        self.sent(3, is_draft=1)
        self.sent(4, is_deleted=1)
        self.add(5, text="\ufffc")
        self.sent(6)
        self.conn.execute("INSERT INTO chat_message_join VALUES (2,6)")
        for args in ({"after_id": 1, "chat_id": 2}, {"after_id": 99}, {"chat_id": 1},
                     *({"after_id": mid} for mid in range(2, 7))):
            self.assertEqual(self.wait(**args), {"error": "anchor_not_found"})
        for args in ({}, {"after_id": True}, {"chat_id": 1.5}, {"chat_id": 2**53}, {"chat_id": 0},
                     {"after_id": 1, "wait_ms": True}, {"chat_id": 1, "wait_ms": 5501},
                     {"chat_id": 1, "service": "SMS"}, {"chat_id": 1, "extra": "x"}):
            self.assertEqual(self.wait(**args), {"error": "invalid_arguments"})
        self.conn.execute("DROP TABLE message")
        self.assertEqual(self.wait(chat_id=1), {"error": "read_failed"})
        self.lookup.assert_not_called()
