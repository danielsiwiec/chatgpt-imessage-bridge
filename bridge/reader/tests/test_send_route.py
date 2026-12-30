"""Route checks use a disposable metadata-only store and mock Contacts."""
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from bridge.reader.send_route import route
from bridge.reader.database import _read_only


class RouteTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.resources = Path(folder.name)
        self.db = self.resources / "fixture.db"
        self.names = self.enterContext(patch("bridge.reader.inbox_names.contact_names", return_value={}))
        self.reverse = self.enterContext(patch("bridge.reader.inbox_names._batch",
                                               return_value=({"+12025550123":"Alex Sample"},set())))

    def resolve(self, **args):
        return route(self.db, args, self.resources)

    def test_direct_does_not_require_store_or_contacts(self):
        for handle in ("+12025550123", "Alice+work@example.invalid"):
            self.assertEqual(self.resolve(recipient=handle), {"participants": [handle], "guid": ""})
        self.names.assert_not_called()
        self.assertFalse(self.db.exists())

    def test_one_strict_selector(self):
        bad = [{}, {"contact": "Alice", "chat_id": 1}, {"text": "fixture"},
               {"recipient": "+12025550123", "approved": True}, {"contact": "1"},
               {"contact": "alice@example.invalid"}, {"contact": "Al\u202eice"}]
        bad += [{"chat_id": v} for v in (True, 0, -2, 2**53, 1.0, "1", None)]
        bad += [{"recipient": v} for v in (
            None, 1234, False, [{}], "…0123", "12025550123", "+01234567890", "+1 2025550123",
            "+12025550123\n", "+1٢025550123", "+12345", "+1" * 9, "+1234567890123456",
            "a@a", "a..b@example.invalid", ".a@example.invalid", "a.@example.invalid",
            "a@-example.invalid", "a@example-.invalid", "a@ex ample.invalid", "a@例.invalid",
            "a" * 65 + "@example.invalid", "a@ex.invalid;other@example.invalid")]
        for args in bad:
            with self.subTest(args=args):
                self.assertEqual(self.resolve(**args), {"error": "invalid_arguments"})
        self.names.assert_not_called()

    def test_name_requires_a_single_verified_address_and_fresh_lookup(self):
        self.assertEqual(self.resolve(contact="Alex"), {"error": "recipient_not_found"})
        self.names.assert_called_once_with("Alex", self.resources, thread_candidates=True)
        self.populate()
        self.names.return_value = {"+12025550123": "Alex Sample"}
        self.assertEqual(self.resolve(contact="Alex"), {
            "participants": ["+12025550123"], "guid": "", "confirmation_name": "Alex Sample"})
        self.names.assert_called_with("Alex", self.resources, sending=True)
        for name in ("Alex Sample", "Alex Second"):
            self.names.return_value["alex@example.invalid"] = name
            self.assertEqual(self.resolve(contact="Alex"), {"error": "ambiguous_recipient"})
        self.names.return_value = {"alex@-example.invalid": "Alex Sample"}
        self.assertEqual(self.resolve(contact="Alex"), {"error": "unverified_route"})
        self.names.side_effect = ValueError("private or incomplete result")
        self.assertEqual(self.resolve(contact="Alex"), {"error": "unverified_route"})
        self.reverse.assert_not_called()

    def populate(self):
        conn = sqlite3.connect(self.db, isolation_level=None)
        self.addCleanup(conn.close)
        conn.executescript("""
            CREATE TABLE chat(ROWID INTEGER PRIMARY KEY, guid TEXT, chat_identifier TEXT,
                style INTEGER, service_name TEXT COLLATE NOCASE, is_archived INTEGER DEFAULT 0);
            CREATE TABLE handle(ROWID INTEGER PRIMARY KEY, id TEXT, service TEXT COLLATE NOCASE);
            CREATE TABLE chat_handle_join(chat_id INTEGER, handle_id INTEGER,
                PRIMARY KEY(chat_id,handle_id)) WITHOUT ROWID;
            CREATE TABLE message(ROWID INTEGER PRIMARY KEY, date INTEGER DEFAULT 10,
                service TEXT DEFAULT 'iMessage', is_from_me INTEGER DEFAULT 0, is_sent INTEGER DEFAULT 0,
                handle_id INTEGER DEFAULT 1, text TEXT, attributedBody BLOB,
                item_type INTEGER DEFAULT 0, associated_message_type INTEGER DEFAULT 0,
                is_service_message INTEGER DEFAULT 0, is_system_message INTEGER DEFAULT 0);
            CREATE TABLE chat_message_join(chat_id INTEGER, message_id INTEGER,
                PRIMARY KEY(chat_id,message_id)) WITHOUT ROWID;
            INSERT INTO chat VALUES
                (1,'iMessage;-;+12025550123','+12025550123',45,'iMessage',0),
                (2,'iMessage;+;chat123','chat123',43,'iMessage',0);
            INSERT INTO handle VALUES (1,'+12025550123','iMessage'),(2,'alex@example.invalid','iMessage'),
                (3,'+12025550124','iMessage'),(4,'ALEX@example.invalid','iMessage');
            INSERT INTO chat_handle_join VALUES (1,1),(2,1),(2,2);
        """)
        return conn

    def threads(self):
        conn=self.populate()
        self.names.return_value={"+12025550123":"Alex Sample","alex@example.invalid":"Alex Sample"}
        conn.executescript("""
            INSERT INTO message(ROWID,is_from_me,is_sent,handle_id) VALUES(1,1,1,0),(2,0,0,2);
            INSERT INTO chat_message_join VALUES(1,1),(2,2);
        """)
        return conn

    def test_sms_needs_a_direct_destination_and_carrier_history(self):
        conn = self.threads()
        invalid = {"error": "unverified_route"}
        route = lambda: self.resolve(sms_chat_id=1)
        self.assertEqual(route(), invalid)
        self.assertEqual(self.resolve(sms_chat_id=2), invalid)  # group
        for bad in (True, 0, -1, 1.0, "1", 2**53):
            self.assertEqual(self.resolve(sms_chat_id=bad), {"error": "invalid_arguments"})
        self.assertEqual(self.resolve(sms_chat_id=1, chat_id=1), {"error": "invalid_arguments"})
        conn.execute("UPDATE chat SET guid='any;-;+12025550123',service_name='any' WHERE ROWID=1")
        self.assertEqual(route(), invalid)  # history only on iMessage
        conn.execute("UPDATE message SET service='MMS' WHERE ROWID=1")
        self.assertEqual(route(), {"address": "+12025550123", "thread_id": 1,
                                   "thread_guid": "any;-;+12025550123"})
        conn.execute("UPDATE message SET handle_id=2 WHERE ROWID=1")
        self.assertEqual(route(), invalid)  # contradictory outgoing peer
        conn.executescript("""
            UPDATE message SET service='SMS',is_from_me=0,handle_id=1 WHERE ROWID=1;
            UPDATE chat SET service_name='SMS',guid='SMS;-;00123',chat_identifier='00123' WHERE ROWID=1;
            UPDATE handle SET id='00123',service='SMS' WHERE ROWID=1;
        """)
        before = self.db.read_bytes()
        self.assertEqual(route(), {"address":"00123", "thread_id":1, "thread_guid":"SMS;-;00123"})
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(self.resolve(chat_id=1), invalid)
        baseline = sqlite3.connect(":memory:")
        self.addCleanup(baseline.close)
        conn.backup(baseline)
        for query in [
            "UPDATE chat SET style=43 WHERE ROWID=1",
            "UPDATE chat SET is_archived=1 WHERE ROWID=1",
            "UPDATE chat SET guid='SMS;-;00000' WHERE ROWID=1",
            "UPDATE chat SET service_name='iMessage' WHERE ROWID=1",
            "UPDATE message SET handle_id=2 WHERE ROWID=1",
            "UPDATE message SET service='RCS' WHERE ROWID=1",
            "UPDATE handle SET id='00000' WHERE ROWID=1",
            "INSERT INTO chat_handle_join VALUES(1,2)",
            "DELETE FROM chat_handle_join WHERE chat_id=1",
            "INSERT INTO chat_message_join VALUES(2,1)",
            "INSERT INTO chat VALUES(3,'SMS;-;00123','00123',45,'SMS',0)",
        ]:
            with self.subTest(query=query):
                baseline.backup(conn)
                conn.execute(query)
                self.assertEqual(route(), invalid)
        self.names.assert_not_called()
        self.reverse.assert_not_called()

    def test_name_prefers_existing_direct_even_for_sent_only_self_or_unified(self):
        conn=self.threads()
        # A group also matches both addresses. Only direct history is eligible.
        expected={"participants":["+12025550123"],"guid":"","thread_id":1,
                  "thread_guid":"iMessage;-;+12025550123"}
        self.assertEqual(self.resolve(contact="Ale"), {**expected, "confirmation_name": "Alex Sample"})
        self.names.assert_called_once_with("Ale",self.resources,thread_candidates=True)
        self.reverse.assert_called_once_with(["+12025550123"],self.resources,None)
        conn.execute("UPDATE chat SET guid='any;-;+12025550123',service_name='any' WHERE ROWID=1")
        conn.execute("UPDATE handle SET service='SMS' WHERE ROWID=1")
        expected["thread_guid"]="any;-;+12025550123"
        self.assertEqual(self.resolve(contact="Alex"), {**expected, "confirmation_name": "Alex Sample"})
        self.assertEqual(self.resolve(chat_id=1),expected)
        conn.execute("UPDATE message SET service='SMS' WHERE ROWID=1")
        self.assertEqual(self.resolve(chat_id=1),{"error":"unverified_route"})
        self.assertEqual(self.resolve(contact="Alex"),{"error":"ambiguous_recipient"})

    def test_route_lookup_never_reads_message_content(self):
        conn=self.threads()
        conn.execute("UPDATE message SET is_from_me=0,handle_id=1 WHERE ROWID=1")
        seen=set()
        def guarded(path, func):
            def check(db):
                def authorizer(op,table,col,*_):
                    if op==sqlite3.SQLITE_READ and table=="message":
                        seen.add(col)
                        if col in ("text","attributedBody"):
                            return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK
                db.set_authorizer(authorizer)
                return func(db)
            return _read_only(path,check)
        before=self.db.read_bytes()
        with patch("bridge.reader.send_route._read_only",guarded):
            self.assertEqual(self.resolve(contact="Alex")["thread_id"],1)
        self.assertIn("service",seen)
        self.assertFalse({"text","attributedBody"} & seen)
        self.assertEqual(before,self.db.read_bytes())

    def test_reject_second_direct_and_never_choose_by_recency(self):
        conn=self.threads()
        conn.executescript("""
            INSERT INTO chat VALUES (3,'iMessage;-;alex@example.invalid','alex@example.invalid',45,'iMessage',0);
            INSERT INTO chat_handle_join VALUES(3,2);
            INSERT INTO message(ROWID,date,handle_id) VALUES(3,9999999,2);
            INSERT INTO chat_message_join VALUES(3,3);
        """)
        self.assertEqual(self.resolve(contact="Ale"), {
            "resolution": "ambiguous", "messages": [], "truncated": False,
            "candidates": [
                {"id": 1, "name": "Alex Sample", "peer": "…0123"},
                {"id": 3, "name": "Alex Sample", "peer": "[email]"},
            ],
        })
        self.reverse.assert_not_called()
        self.names.assert_called_once()

    def test_changed_or_unverifiable_peer_does_not_fall_back(self):
        conn=self.threads()
        for reverse in (None,({},set()),({"+12025550123":"Other Person"},set())):
            self.reverse.return_value=reverse
            self.assertEqual(self.resolve(contact="Alex"),{"error":"unverified_route"})
        self.names.return_value={"+12025550123":"Alex Sample"}
        self.reverse.return_value=({"+12025550123":"Alex Sample"},set())
        for sql in (
            "UPDATE chat SET is_archived=1 WHERE ROWID=1",
            "DELETE FROM chat_handle_join WHERE chat_id=1",
            "INSERT INTO chat_handle_join VALUES(1,3)",
            "UPDATE chat SET guid='any;-;+12025550124' WHERE ROWID=1",
            "INSERT INTO chat_message_join VALUES(2,1)",
            "UPDATE message SET is_from_me=0,handle_id=3 WHERE ROWID=1",
            "DROP TABLE chat_message_join",
        ):
            with self.subTest(sql=sql):
                conn.execute("SAVEPOINT fixture")
                conn.execute(sql)
                # The reader opens an independent connection.
                conn.execute("RELEASE fixture")
                self.assertEqual(self.resolve(contact="Alex"),{"error":"unverified_route"})
                conn.close()
                self.db.unlink()
                conn=self.threads()
                self.names.return_value={"+12025550123":"Alex Sample"}
        self.assertTrue(all(c.kwargs=={"thread_candidates":True} for c in self.names.call_args_list))

    def test_exact_guid_and_fresh_membership_snapshot(self):
        conn = self.populate()
        before = self.db.read_bytes()
        self.assertEqual(self.resolve(chat_id=1), {
            "participants": ["+12025550123"], "guid": "iMessage;-;+12025550123"})
        self.assertEqual(self.resolve(chat_id=2), {
            "participants": ["+12025550123", "alex@example.invalid"], "guid": "iMessage;+;chat123"})
        self.assertEqual(self.db.read_bytes(), before)
        conn.execute("INSERT INTO chat_handle_join VALUES (2,3)")
        self.assertEqual(self.resolve(chat_id=2), {
            "participants": ["+12025550123", "+12025550124", "alex@example.invalid"],
            "guid": "iMessage;+;chat123"})
        self.names.assert_not_called()

    def test_ambiguous_inactive_mismatched_or_incomplete_snapshot(self):
        error = {"error": "unverified_route"}
        self.assertEqual(self.resolve(chat_id=1), error)
        conn = self.populate()
        self.assertEqual(self.resolve(chat_id=3), error)
        for chat_id, mutation in (
            (1, "UPDATE chat SET guid='any;-;+12025550123' WHERE ROWID=1"),
            (1, "UPDATE chat SET chat_identifier='+12025550124' WHERE ROWID=1"),
            (1, "UPDATE chat SET style=43 WHERE ROWID=1"),
            (1, "UPDATE handle SET id='+12025550124' WHERE ROWID=1"),
            (1, "INSERT INTO chat_handle_join VALUES(1,3)"),
            (1, "UPDATE chat SET is_archived=1"),
            (1, "UPDATE chat SET service_name='SMS'"),
            (2, "UPDATE chat SET service_name='imessage'"),
            (2, "UPDATE chat SET guid='iMessage;+;chatA', chat_identifier='chatA'"),
            (2, "UPDATE chat SET guid='iMessage;+;chat321' WHERE ROWID=2"),
            (2, "UPDATE chat SET guid='imessage;+;chat123' WHERE ROWID=1"),
            (2, "UPDATE handle SET service='SMS' WHERE ROWID=2"),
            (2, "UPDATE handle SET id='2025550123' WHERE ROWID=1"),
            (2, "INSERT INTO chat_handle_join VALUES(2,99)"),
            (2, "INSERT INTO chat_handle_join VALUES(2,4)"),
            (2, "DELETE FROM chat_handle_join WHERE chat_id=2 AND handle_id=1"),
            (2, "DROP TABLE chat_handle_join"),
            (2, "DROP TABLE handle"),
            (2, "ALTER TABLE chat DROP COLUMN service_name"),
        ):
            with self.subTest(mutation=mutation):
                conn.execute(mutation)
                self.assertEqual(self.resolve(chat_id=chat_id), error)
                conn.close()
                self.db.unlink()
                conn = self.populate()

    def test_no_partial_groups(self):
        conn = self.populate()
        for member in range(5, 24):
            conn.execute("INSERT INTO handle VALUES(?,?,'iMessage')", (member, f"+120255501{member + 30:02d}"))
            conn.execute("INSERT INTO chat_handle_join VALUES(2,?)", (member,))
        self.assertEqual(self.resolve(chat_id=2), {"error": "unverified_route"})

    def test_stale_membership_flags_require_recheck(self):
        conn = self.populate()
        conn.execute("ALTER TABLE chat_handle_join ADD COLUMN is_removed INTEGER DEFAULT 0")
        conn.execute("UPDATE chat_handle_join SET is_removed=1 WHERE handle_id=2")
        self.assertEqual(self.resolve(chat_id=2), {"error": "unverified_route"})
        conn.execute("UPDATE chat_handle_join SET is_removed=0")
        conn.execute("ALTER TABLE handle ADD COLUMN is_inactive INTEGER DEFAULT 0")
        conn.execute("UPDATE handle SET is_inactive=1 WHERE ROWID=1")
        self.assertEqual(self.resolve(chat_id=2), {"error": "unverified_route"})
