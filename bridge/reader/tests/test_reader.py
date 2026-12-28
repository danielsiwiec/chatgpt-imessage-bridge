"""Exercise the request boundary and read-only connection on synthetic stores."""

import json
from pathlib import Path
import plistlib
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from bridge.reader import database, reader


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.directory / "example #1?.db"

    def schema(self):
        conn = sqlite3.connect(self.db, isolation_level=None)
        self.addCleanup(conn.close)
        conn.executescript("""
            CREATE TABLE message(service, date, is_from_me, is_sent, text, handle_id,
                item_type, associated_message_type, is_service_message, is_system_message);
            CREATE TABLE chat(guid, chat_identifier, style);
            CREATE TABLE handle(id);
            CREATE TABLE chat_handle_join(chat_id, handle_id, PRIMARY KEY(chat_id, handle_id))
                WITHOUT ROWID;
            CREATE TABLE chat_message_join(chat_id, message_id, PRIMARY KEY(chat_id, message_id))
                WITHOUT ROWID;
        """)
        return conn

    def call(self, op, args=None):
        payload = json.dumps({"op": op, "args": {} if args is None else args}).encode()
        return reader.request(payload, self.db, self.directory)

    def test_status_selects_no_conversation_data(self):
        self.schema()
        connect = sqlite3.connect
        reads = []

        def observe(action, table, column, *unused):
            if action == sqlite3.SQLITE_READ:
                reads.append(table)
            return sqlite3.SQLITE_OK

        def monitored(path, **kwargs):
            self.assertTrue(path.endswith("?mode=ro"))
            self.assertTrue(kwargs["uri"])
            conn = connect(path, **kwargs)
            conn.set_authorizer(observe)
            return conn

        with patch.object(sqlite3, "connect", monitored):
            self.assertEqual(self.call("status"), {"read_access": True})
        self.assertTrue(set(reads).isdisjoint({"message", "chat", "handle", "chat_handle_join",
                                             "chat_message_join"}))

    def test_reject_incompatible_database_objects(self):
        conn = self.schema()
        conn.execute("DROP TABLE handle")
        self.assertEqual(self.call("status"), {"error": "database_schema_mismatch"})
        conn.execute("CREATE VIEW handle AS SELECT text AS id FROM message")
        self.assertEqual(self.call("status"), {"error": "database_schema_mismatch"})

    def test_missing_empty_and_corrupt(self):
        self.assertEqual(self.call("status"), {"error": "database_missing"})
        self.assertFalse(self.db.exists())
        self.db.touch()
        self.assertEqual(self.call("status"), {"error": "database_empty"})
        self.db.write_bytes(b"Not a database")
        self.assertEqual(self.call("status"), {"error": "sqlite_metadata_failed"})

    def test_symlinks_are_rejected(self):
        self.schema()
        alias = self.directory / "alias"
        alias.symlink_to(self.db)
        self.assertIn("error", database.status(alias))
        self.assertEqual(database._read_only(alias, lambda c: None), {"error": "database_not_regular"})

    def test_read_only_store_with_live_wal(self):
        conn = self.schema()
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("INSERT INTO handle VALUES ('example@example.invalid')")

        def read(snapshot):
            self.assertEqual(snapshot.execute("PRAGMA query_only").fetchone(), (1,))
            self.assertEqual(snapshot.execute("PRAGMA trusted_schema").fetchone(), (0,))
            self.assertTrue(snapshot.in_transaction)
            with self.assertRaises(sqlite3.OperationalError):
                snapshot.execute("DELETE FROM handle")
            return snapshot.execute("SELECT count(*) FROM handle").fetchone()

        self.assertEqual(database._read_only(self.db, read), (1,))

    def test_only_valid_bounded_requests_are_dispatched(self):
        with patch.object(sqlite3, "connect") as connect:
            for body in (b"", b"[]", b"\xff", b'{"op":"status","args":{},"args":{}}',
                         b'{"op":"status","args":{}}' + b" " * 4096,
                         b'{"op":"status","args":{},"path":"elsewhere"}'):
                self.assertEqual(reader.request(body, self.db, self.directory), {"error": "invalid_arguments"})
            for op, args in (("status", {"anything": 1}), ("status", []), ([], {}),
                             ("inbox_other", {}), ("send", {}), ("send_route", {"approved": True})):
                self.assertEqual(self.call(op, args), {"error": "invalid_arguments"})
            connect.assert_not_called()

    def test_dispatch_empty_inbox_and_resolve_only(self):
        self.schema()
        self.assertEqual(self.call("inbox_recent"), {"messages": [], "truncated": False})
        self.assertEqual(self.call("send_route", {"recipient": "one@example.invalid"}),
                         {"participants": ["one@example.invalid"], "guid": ""})

    def test_host_and_account_must_both_match(self):
        host = str(uuid4())
        info = plistlib.dumps([{"_items": [{"platform_UUID": host}]}])
        uid = self.directory / "host-uid"
        machine = self.directory / "host-uuid"
        uid.write_text("1000\n")
        machine.write_text(host)
        with patch.object(reader.subprocess, "check_output", return_value=info), \
                patch.object(reader.os, "getuid", return_value=1000), \
                patch.object(reader.os, "geteuid", return_value=1000) as effective:
            self.assertTrue(reader.enrolled(self.directory))
            machine.write_text(str(uuid4()))
            self.assertFalse(reader.enrolled(self.directory))
            machine.write_text(host)
            uid.write_text("1001")
            self.assertFalse(reader.enrolled(self.directory))
            uid.write_text("1000")
            effective.return_value = 0
            self.assertFalse(reader.enrolled(self.directory))

    def test_identity_failure_never_dispatches_or_discloses_diagnostics(self):
        with patch.object(reader, "sys") as runtime, patch.object(reader, "enrolled") as enrolled:
            runtime.flags.isolated = False
            self.assertEqual(reader.main(), {"error": "wrong_machine"})
            enrolled.assert_not_called()
            runtime.flags.isolated = runtime.flags.no_site = True
            enrolled.return_value = False
            self.assertEqual(reader.main(), {"error": "wrong_machine"})
            enrolled.side_effect = subprocess.TimeoutExpired("private", 2)
            self.assertEqual(reader.main(), {"error": "identity_timeout"})
            enrolled.side_effect = ValueError("private")
            self.assertEqual(reader.main(), {"error": "identity_check_failed"})
            runtime.stdin.buffer.read.assert_not_called()
