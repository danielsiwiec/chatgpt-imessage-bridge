"""Only synthetic chat entries and files in a disposable directory."""

from hashlib import sha256
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from bridge.reader.attachment_receipt import attachment_receipt


class FileReceiptTests(unittest.TestCase):
    address = "+12025550125"
    payload = b"synthetic attachment\n"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name).resolve() / "fixture.db"
        self.path = self.db.parent / "Attachments" / "aa" / "11" / "fixture" / "note.txt"
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(self.payload)
        self.conn = sqlite3.connect(self.db, isolation_level=None)
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE message(ROWID INTEGER PRIMARY KEY, date INTEGER, service TEXT DEFAULT 'iMessage',
                is_from_me INTEGER DEFAULT 1, is_sent INTEGER DEFAULT 1, is_finished INTEGER DEFAULT 1,
                is_delivered INTEGER DEFAULT 0, text TEXT, handle_id INTEGER DEFAULT 0,
                is_service_message INTEGER DEFAULT 0, is_system_message INTEGER DEFAULT 0,
                item_type INTEGER DEFAULT 0, associated_message_type INTEGER DEFAULT 0,
                associated_message_guid TEXT, error INTEGER DEFAULT 0,
                is_draft INTEGER DEFAULT 0, is_deleted INTEGER DEFAULT 0, cache_has_attachments INTEGER DEFAULT 1);
            CREATE TABLE handle(ROWID INTEGER PRIMARY KEY,id TEXT);
            INSERT INTO handle VALUES (1,'+12025550125'), (2,'peer@example.invalid'), (3,'05432');
            CREATE TABLE chat(ROWID INTEGER PRIMARY KEY,guid TEXT,style INTEGER,chat_identifier TEXT);
            INSERT INTO chat VALUES (1,'any;-;+12025550125',45,'+12025550125'),
                (2,'iMessage;-;peer@example.invalid',45,'peer@example.invalid'),
                (3,'SMS;-;05432',45,'05432'), (4,'iMessage;+;chat1',43,'chat1');
            CREATE TABLE chat_message_join(chat_id INTEGER,message_id INTEGER,
                PRIMARY KEY(chat_id,message_id)) WITHOUT ROWID;
            CREATE TABLE chat_handle_join(chat_id INTEGER,handle_id INTEGER,
                PRIMARY KEY(chat_id,handle_id)) WITHOUT ROWID;
            INSERT INTO chat_handle_join VALUES (1,1),(2,2),(3,3),(4,1),(4,2);
            CREATE TABLE attachment(ROWID INTEGER PRIMARY KEY,filename TEXT,transfer_name TEXT,
                total_bytes INTEGER,is_sticker INTEGER DEFAULT 0);
            CREATE TABLE message_attachment_join(message_id INTEGER,attachment_id INTEGER,
                PRIMARY KEY(message_id,attachment_id)) WITHOUT ROWID;
        """)
        self.conn.execute("INSERT INTO attachment VALUES (13,?,?,?,0)",
                          (str(self.path), self.path.name, len(self.payload)))
        self.add()
        self.begin()

    def begin(self, address=address, service="imessage"):
        initial = {"address": address, "service": service}
        base = attachment_receipt(self.db, initial)
        self.assertEqual(set(base), {"watermark", "store", "since_ms"})
        self.args = dict(initial, **base, file_name=self.path.name, size=len(self.payload),
                         sha256=sha256(self.payload).hexdigest(), wait_ms=0)

    def add(self, chat=1, link=True, **values):
        values.setdefault("date", time.time_ns() - 978307200 * 10**9)
        mid = self.conn.execute(f"INSERT INTO message({','.join(values)}) VALUES"
                                f"({','.join('?' for _ in values)})", tuple(values.values())).lastrowid
        if chat:
            self.conn.execute("INSERT INTO chat_message_join VALUES (?,?)", (chat, mid))
        if link:
            self.conn.execute("INSERT INTO message_attachment_join VALUES (?,13)", (mid,))
        return mid

    def check(self, status="unverified", mid=None, **changed):
        expected = {"status": status}
        if mid:
            expected.update(message_id=mid, attachment_id=13)
        self.assertEqual(attachment_receipt(self.db, {**self.args, **changed}), expected)

    def test_requires_fresh_unique_record(self):
        self.assertEqual(self.args["watermark"], 1)
        self.check()
        mid = self.add(handle_id=1)
        self.check("sent", mid)
        self.add()
        self.check()

    def test_routes(self):
        for address, selector, service, chat in [
            (self.address, "imessage", "iMessage", 1),
            ("peer@example.invalid", "imessage", "iMessage", 2),
            ("iMessage;+;chat1", "imessage", "iMessage", 4),
            (self.address, "sms", "SMS", 1), ("05432", "sms", "MMS", 3),
        ]:
            with self.subTest(address=address, service=service):
                self.begin(address, selector)
                self.check("sent", self.add(service=service, chat=chat))
        self.conn.execute("UPDATE attachment SET transfer_name=NULL,filename=?",
                          ("~/Library/Messages/Attachments/aa/11/fixture/note.txt",))
        self.begin()
        self.check("sent", self.add())

    def test_recipient_service_and_record_exclusions(self):
        for fields in ({"is_from_me": 0}, {"is_sent": 0}, {"is_finished": 0},
                       {"is_deleted": 1}, {"is_draft": 1}, {"associated_message_guid": "reply"},
                       {"date": 1}, {"handle_id": 2}, {"chat": None}, {"link": False},
                       {"chat": 2}, {"chat": 4}, {"service": "SMS"}, {"service": "RCS"},
                       {"error": 5}, {"is_delivered": 1, "error": 5, "is_sent": 0}):
            with self.subTest(fields=fields):
                self.begin()
                self.add(**fields)
                self.check()
        self.begin(self.address, "sms")
        self.add(service="iMessage")
        self.check()
        self.begin("iMessage;+;chat1")
        self.add(chat=1)
        self.check()

    def test_conflicting_joins(self):
        mid = self.add()
        self.conn.execute("INSERT INTO chat_message_join VALUES (4,?)", (mid,))
        self.check()
        self.conn.execute("DELETE FROM chat_message_join WHERE chat_id=4")
        self.conn.execute("INSERT INTO message_attachment_join VALUES (?,14)", (mid,))
        self.check()
        self.conn.execute("DELETE FROM message_attachment_join WHERE attachment_id=14")
        self.conn.execute("INSERT INTO chat_handle_join VALUES (1,2)")
        self.check()
        self.conn.execute("DELETE FROM chat_handle_join WHERE chat_id=1 AND handle_id=2")
        self.conn.execute("UPDATE chat SET guid='SMS;-;+12025550125' WHERE ROWID=1")
        self.check()

    def test_local_byte_name_and_size_binding(self):
        self.add()
        self.check(sha256="f" * 64)
        self.check(size=len(self.payload) - 1)
        self.check(file_name="other.txt")
        self.conn.execute("UPDATE attachment SET total_bytes=1")
        self.check()
        self.conn.execute("UPDATE attachment SET total_bytes=?", (len(self.payload),))
        self.path.write_bytes(b"x" * len(self.payload))
        self.check()
        self.path.unlink()
        self.check()
        outside = self.db.parent / "outside"
        outside.write_bytes(self.payload)
        self.path.symlink_to(outside)
        self.check()

    def test_exact_failure_and_polling(self):
        self.add(error=4, is_sent=0)
        self.check("failed")
        self.check(sha256="0" * 64)
        self.begin()
        mid = self.add(is_sent=0, is_finished=0)
        def complete(_):
            self.conn.execute("UPDATE message SET is_sent=1,is_finished=1 WHERE ROWID=?", (mid,))
        with patch("bridge.reader.attachment_receipt.time.sleep", side_effect=complete) as sleep:
            self.check("sent", mid, wait_ms=800)
            sleep.assert_called_once()

    def test_only_a_separate_verified_copy_permits_removing_the_staged_file(self):
        stage = "01234567-89ab-4444-8000-000000000000"
        staged = self.db.parent / "Attachments" / stage / self.path.name
        staged.parent.mkdir()
        staged.write_bytes(self.payload)
        mid = self.add()
        check = lambda: attachment_receipt(self.db, dict(self.args, stage_id=stage))
        self.assertEqual(check(), {"status": "sent", "message_id": mid, "attachment_id": 13, "copied": True})
        self.conn.execute("UPDATE attachment SET filename=?", (str(staged),))
        self.check("sent", mid, stage_id=stage)
        self.conn.execute("UPDATE attachment SET filename=?",
                          (f"~/Library/Messages/Attachments/{stage}/note.txt",))
        self.check("sent", mid, stage_id=stage)
        self.check(stage_id="../stage")
        staged.unlink()
        self.check(stage_id=stage)

    def test_malformed_requests_and_changed_schema(self):
        self.add()
        for changed in ({"file_name": "../note.txt"}, {"store": "0" * 64}, {"since_ms": 0},
                        {"wait_ms": True}, {"wait_ms": 4001}, {"size": True}, {"service": "rcs"},
                        {"address": "any;-;" + self.address}, {"watermark": False}, {"extra": 1}):
            self.check(**changed)
        for args in ({"address": "05432", "service": "imessage"},
                     {"address": "iMessage;+;chat1", "service": "sms"}):
            self.assertEqual(attachment_receipt(self.db, args), {"error": "unavailable"})
        self.conn.execute("DROP TABLE attachment")
        self.assertEqual(attachment_receipt(self.db, {"address": self.address, "service": "imessage"}),
                         {"error": "unavailable"})
        self.check()
