"""Synthetic Messages stores only. Never open the signed-in user's files."""

from base64 import b64decode
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from bridge.reader.attachments import attachment_chunk, attachment_sha256
from bridge.reader.inbox import inbox
from bridge.reader.tests.test_typed_body import _archive


class AttachmentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / "chat.db"
        self.file = self.root / "Attachments" / "ab" / "12" / "file" / "image.png"
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(b"example")
        self.conn = sqlite3.connect(self.db, isolation_level=None)
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
            CREATE TABLE message(ROWID INTEGER PRIMARY KEY, date INTEGER DEFAULT 1000,
                service TEXT COLLATE NOCASE DEFAULT 'iMessage', is_from_me INTEGER DEFAULT 0,
                is_read INTEGER DEFAULT 0, is_sent INTEGER DEFAULT 0, is_finished INTEGER DEFAULT 1,
                text TEXT, attributedBody BLOB, is_system_message INTEGER DEFAULT 0,
                is_service_message INTEGER DEFAULT 0, item_type INTEGER DEFAULT 0,
                associated_message_type INTEGER DEFAULT 0, associated_message_guid TEXT,
                is_empty INTEGER DEFAULT 0, is_audio_message INTEGER DEFAULT 0,
                is_draft INTEGER DEFAULT 0, error INTEGER DEFAULT 0,
                cache_has_attachments INTEGER DEFAULT 1, is_deleted INTEGER DEFAULT 0);
            CREATE TABLE chat(ROWID INTEGER PRIMARY KEY, guid TEXT, style INTEGER);
            CREATE TABLE chat_message_join(chat_id INTEGER, message_id INTEGER);
            CREATE TABLE attachment(ROWID INTEGER PRIMARY KEY, filename TEXT, transfer_name TEXT,
                mime_type TEXT, total_bytes INTEGER, hide_attachment INTEGER DEFAULT 0);
            CREATE TABLE message_attachment_join(message_id INTEGER, attachment_id INTEGER,
                PRIMARY KEY(message_id, attachment_id)) WITHOUT ROWID;
            INSERT INTO chat VALUES (1,'any;+;group',43);
            INSERT INTO message(ROWID,text) VALUES (1,'older'),(2,'\ufffc');
            INSERT INTO chat_message_join VALUES (1,1),(1,2);
            INSERT INTO attachment VALUES (7,'~/Library/Messages/Attachments/ab/12/file/image.png',
                                             'image.png','Image/PNG',7,0);
            INSERT INTO message_attachment_join VALUES (2,7);
        """)
        self.args = {"service": "imessage", "message_id": 2, "attachment_id": 7, "offset": 0}

    def read(self, op="recent", **args):
        return inbox(self.db, "inbox_" + op, args, self.root)

    def fetch(self, **overrides):
        return attachment_chunk(self.db, {**self.args, **overrides})

    def test_metadata_only_including_preview_and_history(self):
        before = self.db.read_bytes()
        with patch("bridge.reader.attachments._local_bytes", side_effect=AssertionError):
            for row in (self.read()["messages"][0], self.read("history", chat_id=1)["messages"][0],
                        self.read("unread")["messages"][0], self.read("conversations")["chats"][0]["preview"]):
                self.assertEqual(row["text"], "[Attachment]")
                self.assertEqual(row["attachments"], [
                    {"id": 7, "name": "image.png", "mime_type": "image/png", "size": 7}])
                self.assertTrue(row["unread"])
                self.assertNotIn("Library", str(row))
        self.assertEqual(b64decode(self.fetch()["data_base64"]), b"example")
        self.assertEqual(before, self.db.read_bytes())

    def test_caption_search_and_attachment_without_text(self):
        self.conn.execute("UPDATE message SET text=NULL, attributedBody=? WHERE ROWID=2",
                          (_archive("A note \ufffc"),))
        row = self.read("search", query="note")["messages"][0]
        self.assertEqual(row["text"], "A note")
        self.assertEqual(row["attachments"][0]["id"], 7)
        self.conn.execute("UPDATE message SET text=NULL, attributedBody=NULL, is_audio_message=1, is_empty=1")
        self.assertEqual([m["id"] for m in self.read("unread")["messages"]], [2])
        self.conn.execute("UPDATE attachment SET hide_attachment=1")
        self.assertEqual(self.read("unread")["messages"], [])
        self.assertEqual(self.fetch(), {"error": "attachment_unavailable"})

    def test_service_and_message_binding(self):
        for service in ("SMS", "MMS"):
            self.conn.execute("UPDATE message SET service=? WHERE ROWID=2", (service,))
            self.assertEqual(self.read()["messages"][0]["id"], 1)
            self.assertEqual(self.read(service="sms")["messages"][0]["id"], 2)
            self.assertNotIn("data_base64", self.fetch())
            self.assertEqual(self.fetch(service="sms")["size"], 7)
        for service in ("mms", "sms", "RCS", "imessage", "iMessage "):
            self.conn.execute("UPDATE message SET service=? WHERE ROWID=2", (service,))
            self.assertNotIn("data_base64", self.fetch())
            self.assertNotIn("data_base64", self.fetch(service="sms"))
        self.conn.execute("UPDATE message SET service='iMessage'")
        for fields in ({"message_id": 1}, {"attachment_id": 3}, {"offset": 786432}):
            self.assertEqual(self.fetch(**fields), {"error": "attachment_unavailable"})
        for assignment in ("is_deleted=1", "is_finished=0", "is_from_me=1", "error=4",
                           "associated_message_type=2", "is_draft=1"):
            self.conn.execute(f"UPDATE message SET {assignment} WHERE ROWID=2")
            self.assertEqual(self.fetch(), {"error": "attachment_unavailable"})
            self.conn.execute("""UPDATE message SET is_deleted=0, is_finished=1, is_from_me=0, error=0,
                              associated_message_type=0, is_draft=0 WHERE ROWID=2""")

    def test_missing_mime_for_known_transfer_names(self):
        for name, mime in [("PIC.PNG", "image/png"), ("file.txt", "text/plain"),
                           ("unknown", "application/octet-stream"), ("a.html", "application/octet-stream")]:
            self.conn.execute("UPDATE attachment SET transfer_name=?, mime_type=NULL", (name,))
            self.assertEqual(self.fetch()["mime_type"], mime)
            self.assertEqual(self.read()["messages"][0]["attachments"][0]["mime_type"], mime)

    def test_unavailable_and_malformed_metadata(self):
        for name in ("a/b", "a\\b", "..", ".hidden", "bad\nfile", "a\u202eb", "a" * 129,
                     "verification code 123456"):
            self.conn.execute("UPDATE attachment SET transfer_name=?, mime_type='a/b;arg', filename=NULL", (name,))
            row = self.read()["messages"][0]["attachments"][0]
            self.assertEqual((row["name"], row["mime_type"]), ("Attachment", "application/octet-stream"))
            self.assertEqual(self.fetch(), {"error": "attachment_unavailable"})
        for aid in range(8, 16):
            self.conn.execute("INSERT INTO attachment(ROWID) VALUES(?)", (aid,))
            self.conn.execute("INSERT INTO message_attachment_join VALUES (2,?)", (aid,))
        item = self.read()["messages"][0]
        self.assertTrue(item["attachments_truncated"])
        self.assertEqual([a["id"] for a in item["attachments"]], list(range(7, 15)))

    def test_chunk_and_digest_guards(self):
        buf = b"a" * 786432 + b"last"
        self.file.write_bytes(buf)
        self.assertEqual(self.fetch(), {"error": "attachment_unavailable"})
        self.conn.execute("UPDATE attachment SET filename=?, total_bytes=?", (str(self.file), len(buf)))
        first, last = self.fetch(), self.fetch(offset=786432)
        self.assertEqual(b64decode(first["data_base64"]) + b64decode(last["data_base64"]), buf)
        self.assertEqual((first["size"], last["offset"]), (len(buf), 786432))
        self.assertEqual(attachment_sha256(self.db, str(self.file), len(buf)), sha256(buf).hexdigest())
        self.assertIsNone(attachment_sha256(self.db, str(self.file), 7))
        for fields in ({"offset": True}, {"offset": 1}, {"offset": -786432}, {"service": "other"},
                       {"message_id": False}, {"path": str(self.file)}, {"attachment_id": 2**53}):
            self.assertEqual(self.fetch(**fields), {"error": "invalid_arguments"})
        self.conn.execute("UPDATE attachment SET total_bytes=0")
        with self.file.open("wb") as handle:
            handle.truncate(8 * 1024 * 1024 + 1)
        self.assertEqual(self.fetch(), {"error": "attachment_too_large"})
        self.assertIsNone(attachment_sha256(self.db, str(self.file)))

    def test_deny_path_escape_links_and_non_regular_files(self):
        parent = self.root / "Attachments"
        other = self.root / "other"
        other.write_bytes(b"outside")
        (parent / "symlink").symlink_to(other)
        (parent / "dir").symlink_to(self.root)
        os.link(other, parent / "hardlink")
        os.mkfifo(parent / "pipe")
        for path in (str(other), str(parent / "../other"), "~/Library/Messages/Attachments/../other",
                     str(parent / "symlink"), str(parent / "dir" / "other"), str(parent / "hardlink"),
                     str(parent / "pipe"), str(self.file.parent), "image.png", str(self.file) + "\x00"):
            self.conn.execute("UPDATE attachment SET filename=?", (path,))
            self.assertEqual(self.fetch(), {"error": "attachment_unavailable"})
            self.assertIsNone(attachment_sha256(self.db, path))
        parent.rename(self.root / "moved")
        parent.symlink_to(self.root / "moved")
        self.assertIsNone(attachment_sha256(self.db, str(self.file)))
