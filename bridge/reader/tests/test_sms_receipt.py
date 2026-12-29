"""Synthetic Messages records for one-attempt SMS evidence."""

from hashlib import sha256
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from bridge.reader.sms_receipt import observe, sms_receipt
from bridge.reader.tests.test_typed_body import _archive


class ReceiptTests(unittest.TestCase):
    address = "00551"
    body = "Exact body 🎈\n"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "fixture.db"
        self.conn = sqlite3.connect(self.db, isolation_level=None)
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE message(ROWID INTEGER PRIMARY KEY, date INTEGER,
                service TEXT COLLATE NOCASE DEFAULT 'SMS', is_from_me INTEGER DEFAULT 1,
                is_sent INTEGER DEFAULT 1, is_finished INTEGER DEFAULT 1, is_delivered INTEGER DEFAULT 0,
                text TEXT, attributedBody BLOB, handle_id INTEGER DEFAULT 0,
                is_system_message INTEGER DEFAULT 0, is_service_message INTEGER DEFAULT 0,
                item_type INTEGER DEFAULT 0, associated_message_type INTEGER DEFAULT 0,
                associated_message_guid TEXT, is_draft INTEGER DEFAULT 0, error INTEGER DEFAULT 0,
                cache_has_attachments INTEGER DEFAULT 0, schedule_state INTEGER DEFAULT 0,
                is_deleted INTEGER DEFAULT 0, subject TEXT);
            CREATE TABLE handle(ROWID INTEGER PRIMARY KEY, id TEXT);
            INSERT INTO handle VALUES (1,'00551'), (2,'10551'), (3,'+12025550123');
            CREATE TABLE chat(ROWID INTEGER PRIMARY KEY, guid TEXT, style INTEGER, chat_identifier TEXT);
            INSERT INTO chat VALUES (1,'SMS;-;00551',45,'00551'), (2,'SMS;-;10551',45,'10551'),
                (3,'any;-;+12025550123',45,'+12025550123'), (4,'any;+;group',43,'group');
            CREATE TABLE chat_message_join(chat_id INTEGER, message_id INTEGER,
                PRIMARY KEY (chat_id,message_id)) WITHOUT ROWID;
            CREATE TABLE chat_handle_join(chat_id INTEGER, handle_id INTEGER,
                PRIMARY KEY (chat_id,handle_id)) WITHOUT ROWID;
            INSERT INTO chat_handle_join VALUES (1,1),(2,2),(3,3),(4,1),(4,2);
        """)
        self.add()
        self.args = self.baseline(self.address)

    def baseline(self, address):
        base = sms_receipt(self.db, {"address": address})
        self.assertEqual(set(base), {"watermark", "store", "since_ms"})
        return dict(base, address=address, sha256=sha256(self.body.encode()).hexdigest(), wait_ms=0)

    def add(self, chat=1, **fields):
        fields.setdefault("date", time.time_ns() - 978307200 * 10**9)
        fields.setdefault("text", self.body)
        mid = self.conn.execute(f"INSERT INTO message({','.join(fields)}) VALUES"
                                f"({','.join('?' for _ in fields)})", tuple(fields.values())).lastrowid
        if chat:
            self.conn.execute("INSERT INTO chat_message_join VALUES (?,?)", (chat, mid))
        return mid

    def check(self, expected="unverified", message_id=None, **overrides):
        proof = {"status": expected}
        if expected == "sent":
            self.assertIsNotNone(message_id)
            proof["message_id"] = message_id
        self.assertEqual(sms_receipt(self.db, {**self.args, **overrides}), proof)

    def test_id_time_and_ambiguity(self):
        self.assertEqual(self.args["watermark"], 1)
        self.check()
        self.add(date=1)
        self.check()
        self.args = self.baseline(self.address)
        mid = self.add()
        self.check("sent", mid)
        self.add()
        self.check()
        self.assertEqual(observe(self.db, self.args), {"count": 2, "status": "unverified"})

    def test_full_number_unified_chat_timestamp_units_and_archived_text(self):
        for divisor in [1, 1000, 10**6, 10**9]:
            self.args = self.baseline("+12025550123")
            mid = self.add(chat=3, handle_id=3, is_delivered=1, text=None, attributedBody=_archive(self.body),
                           date=(time.time_ns() - 978307200 * 10**9) // divisor)
            self.check("sent", mid)

    def test_no_false_success(self):
        for fields in [{"is_from_me": 0}, {"service": "iMessage"}, {"service": "RCS"}, {"service": "sms"},
                       {"error": 5}, {"error": None}, {"is_finished": 0}, {"is_sent": 0}, {"is_draft": 1},
                       {"is_deleted": 1}, {"schedule_state": 1}, {"cache_has_attachments": 1},
                       {"associated_message_guid": "reaction"}, {"subject": "other"},
                       {"text": self.body.strip()}, {"text": None, "attributedBody": b"bad"},
                       {"text": "wrong", "attributedBody": _archive(self.body)},
                       {"handle_id": 2}, {"chat": 2}, {"chat": 4}, {"chat": None, "handle_id": 1}]:
            with self.subTest(fields=fields):
                self.args = self.baseline(self.address)
                self.add(**fields)
                self.check()

    def test_multi_party_multi_chat_and_identifier_conflicts(self):
        mid = self.add()
        self.conn.execute("INSERT INTO chat_message_join VALUES (4,?)", (mid,))
        self.check()
        self.conn.execute("DELETE FROM chat_message_join WHERE chat_id=4")
        self.conn.execute("INSERT INTO chat_handle_join VALUES (1,2)")
        self.check()
        self.conn.execute("DELETE FROM chat_handle_join WHERE handle_id=2")
        self.conn.execute("UPDATE chat SET guid='SMS;-;10551' WHERE ROWID=1")
        self.check()

    def test_explicit_failure_and_local_observation(self):
        self.add(is_sent=0, error=5)
        self.check("failed")
        self.assertEqual(observe(self.db, self.args), {
            "status": "failed", "count": 1, "match": True, "finished": True,
            "sent": False, "delivered": False, "service": "sms", "error_code": 5})
        self.conn.execute("UPDATE message SET text=NULL, service='iMessage'")
        self.check()
        result = observe(self.db, self.args)
        self.assertEqual(result["service"], "imessage")
        self.assertIsNone(result["match"])
        self.assertNotIn(self.address, str(result))

    def test_post_uses_fresh_snapshots(self):
        mid = self.add(is_sent=0, is_finished=0)
        def finish(_):
            self.conn.execute("UPDATE message SET is_sent=1,is_finished=1")
        with patch("bridge.reader.sms_receipt.time.sleep", side_effect=finish) as sleep:
            self.check("sent", mid, wait_ms=1000)
            sleep.assert_called_once()

    def test_recheck_between_two_sends_to_same_address(self):
        first = self.add(is_sent=0, is_finished=0)
        self.check()
        later = self.baseline(self.address)
        second = self.add()
        self.assertEqual(sms_receipt(self.db, later), {"status": "sent", "message_id": second})
        self.check(through_id=later["watermark"])
        self.conn.execute("UPDATE message SET is_sent=1,is_finished=1 WHERE ROWID=?", (first,))
        self.check("sent", first, through_id=later["watermark"])
        self.check()  # Two identical texts without a boundary are ambiguous.
        self.check(through_id=second)
        self.conn.execute("UPDATE message SET text='other' WHERE ROWID=?", (first,))
        self.check(through_id=later["watermark"])

    def test_deferred_proof_requires_one_exact_finished_candidate(self):
        self.add(text="different earlier text")
        self.add(text=None, attributedBody=_archive("different later text"))
        mid = self.add(is_sent=0, is_finished=0, error=5)
        self.check()  # A transient error on a pending row is not terminal.
        self.conn.execute("UPDATE message SET is_sent=1, is_finished=1, error=0 WHERE ROWID=?", (mid,))
        self.add(service="iMessage")  # Same body and address, different service.
        self.check("sent", mid)
        pending = self.add(text="partial", is_sent=0, is_finished=0)
        self.check()
        self.conn.execute("UPDATE message SET is_sent=1, is_finished=1 WHERE ROWID=?", (pending,))
        self.check("sent", mid)
        self.add(text=None, attributedBody=b"malformed")
        self.check()

    def test_deferred_proof_conflicts_and_bounded_scan(self):
        mid = self.add()
        self.add()
        self.check()
        self.check("sent", mid, through_id=mid)
        self.args = self.baseline(self.address)
        self.add()
        for _ in range(16):
            self.add(text="different")
        self.check()  # Do not infer a unique candidate from a partial page.

    def test_no_id_from_failed_or_out_of_range_rows(self):
        self.add(ROWID=2**53)
        self.check()
        self.assertEqual(sms_receipt(self.db, {"address": self.address}), {"error": "unavailable"})

    def test_invalid_inputs_inaccessible_or_changed_store(self):
        self.add()
        for invalid in [{"address": "551"}, {"address": " 00551"}, {"store": "0" * 64},
                        {"since_ms": 0}, {"watermark": False}, {"wait_ms": True},
                        {"through_id": True}, {"through_id": 2**53}, {"through_id": 2.0},
                        {"through_id": self.args["watermark"]}, {"wait_ms": 4001},
                        {"wait_ms": -1}, {"sha256": ""}, {"extra": 1}]:
            self.check(**invalid)
        self.assertEqual(sms_receipt(self.db, {"address": "bad"}), {"error": "unavailable"})
        self.conn.execute("DROP TABLE chat_handle_join")
        self.check()
        self.assertEqual(sms_receipt(self.db, {"address": self.address}), {"error": "unavailable"})
        self.db.rename(self.db.with_suffix(".gone"))
        self.check()
        self.assertFalse(self.db.exists())
