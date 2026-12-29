"""Synthetic databases and mocked Contacts only. No platform data or agents."""
from pathlib import Path
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from bridge.reader.inbox import inbox
from bridge.reader.tests.test_typed_body import _archive, _styled_archive


class InboxTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.resources = Path(tmp.name)
        self.db = self.resources / "fixture.db"
        self.conn = sqlite3.connect(self.db, isolation_level=None)
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
            CREATE TABLE message(ROWID INTEGER PRIMARY KEY, date INTEGER,
                service TEXT COLLATE NOCASE DEFAULT 'iMessage', is_from_me INTEGER DEFAULT 0,
                is_read INTEGER DEFAULT 0, is_sent INTEGER DEFAULT 0, is_finished INTEGER DEFAULT 1,
                text TEXT DEFAULT 'fixture', attributedBody BLOB, handle_id INTEGER DEFAULT 1,
                is_system_message INTEGER DEFAULT 0, is_service_message INTEGER DEFAULT 0,
                item_type INTEGER DEFAULT 0, associated_message_type INTEGER DEFAULT 0,
                associated_message_guid TEXT, date_retracted INTEGER DEFAULT 0,
                is_draft INTEGER DEFAULT 0, error INTEGER DEFAULT 0,
                cache_has_attachments INTEGER DEFAULT 0, schedule_state INTEGER DEFAULT 0,
                is_spam INTEGER DEFAULT 0, is_deleted INTEGER DEFAULT 0, account TEXT, subject TEXT);
            CREATE TABLE handle(ROWID INTEGER PRIMARY KEY, id TEXT, private TEXT);
            INSERT INTO handle VALUES (1,'+12025550123','omit'), (2,'user@example.invalid','omit');
            CREATE TABLE chat(ROWID INTEGER PRIMARY KEY, guid TEXT, style INTEGER,
                              chat_identifier TEXT, display_name TEXT);
            INSERT INTO chat VALUES
                (1,'any;-;+12025550123',45,'+12025550123',''),
                (2,'any;+;chat-sample',43,'chat-sample','Team'),
                (3,'iMessage;-;user@example.invalid',45,'user@example.invalid',NULL);
            CREATE TABLE chat_message_join(chat_id INTEGER, message_id INTEGER,
                PRIMARY KEY (chat_id,message_id)) WITHOUT ROWID;
            CREATE TABLE chat_handle_join(chat_id INTEGER, handle_id INTEGER,
                PRIMARY KEY (chat_id,handle_id)) WITHOUT ROWID;
            INSERT INTO chat_handle_join VALUES (1,1),(2,1),(2,2),(3,2);
        """)
        mocked = patch("bridge.reader.inbox._resolve", return_value=(
            {"+12025550123": "Example Person", "USER@example.invalid": "Email Person"}, set()))
        self.resolve = mocked.start()
        self.addCleanup(mocked.stop)
        self.contacts = self.enterContext(patch("bridge.reader.inbox_names.contact_names",
                                               return_value={"+12025550123": "Example Person"}))

    def add(self, mid, chat=1, **fields):
        fields.setdefault("date", mid)
        self.conn.execute(f"INSERT INTO message(ROWID,{','.join(fields)}) VALUES"
                          f"(?,{','.join('?' for _ in fields)})", (mid, *fields.values()))
        if chat:
            self.conn.execute("INSERT INTO chat_message_join VALUES (?,?)", (chat, mid))

    def read(self, op, **args):
        return inbox(self.db, "inbox_" + op, args, self.resources)

    def test_sms_short_code_exact_direct_thread_and_outgoing_evidence(self):
        self.conn.executescript("""
            ALTER TABLE message ADD COLUMN is_delivered INTEGER DEFAULT 0;
            INSERT INTO handle VALUES (4,'005551','omit'), (5,'105551','omit');
            INSERT INTO chat VALUES
                (4,'SMS;-;005551',45,'005551',NULL),
                (5,'any;-;105551',45,'105551',NULL);
            INSERT INTO chat_handle_join VALUES (4,4),(5,5),(2,4);
        """)
        target = {"service": "sms", "sms_address": "005551"}
        for i in range(1, 7):
            self.add(i, chat=4, handle_id=4, service="SMS", text="reply")
        self.add(7, chat=4, handle_id=0, service="SMS", is_from_me=1, is_sent=1)
        self.add(8, chat=4, handle_id=4, service="SMS", is_from_me=1, is_sent=1, is_delivered=1)
        # A valid thread alone does not establish that an attempt was sent.
        for i, fields in enumerate([{"error": 1}, {"is_sent": 0}, {"is_finished": 0},
                                    {"is_draft": 1}, {"is_deleted": 1}], 9):
            self.add(i, chat=4, handle_id=4, service="SMS", is_from_me=1,
                     **{"is_sent": 1, **fields})
        self.add(14, chat=2, handle_id=4, service="SMS")
        self.add(15, chat=5, handle_id=5, service="SMS")
        self.add(16, chat=4, handle_id=5, service="SMS")
        self.add(17, chat=4, handle_id=5, service="SMS", is_from_me=1, is_sent=1)
        self.add(18, chat=4, handle_id=4, service="SMS")
        self.conn.execute("INSERT INTO chat_message_join VALUES (2,18)")
        self.add(19, chat=4, handle_id=4, service="RCS")
        self.add(20, chat=4, handle_id=4)
        before = self.db.read_bytes()
        result = self.read("recent", **target)
        self.assertEqual([m["id"] for m in result["messages"]], [8, 7, 6, 5, 4])
        self.assertTrue(result["truncated"])
        for m in result["messages"]:
            self.assertEqual((m["chat_id"], m["service"], m["peer"]), (4, "sms", "…5551"))
        self.assertNotIn("005551", str(result))
        received = self.read("recent", **target, direction="received", limit=1)["messages"]
        self.assertEqual([m["id"] for m in received], [6])
        self.assertNotIn("send_status", received[0])
        self.assertEqual(received[0]["sender"], "…5551")
        outgoing = self.read("recent", **target, direction="sent")["messages"]
        self.assertEqual([(m["id"], m["send_status"]) for m in outgoing],
                         [(8, "delivered"), (7, "sent")])
        self.assertEqual(self.read("list", service="sms", match="005551")["chats"][0]["id"], 4)
        self.assertEqual(self.read("recent", service="sms", sms_address="5551")["resolution"], "not_found")
        self.contacts.assert_not_called()
        self.resolve.assert_not_called()
        self.assertEqual(before, self.db.read_bytes())

    def test_sms_contact_history_search_unread_and_preview_service_isolation(self):
        self.add(1, service="SMS", text="verification code 123456")
        self.add(2, service="SMS", text=None, attributedBody=_archive("Incoming status"))
        self.add(3, service="SMS", text="Status requested", is_sent=1, is_from_me=1)
        self.add(4, text="Another status")
        for i, service in enumerate(("RCS", "sms", "SMS ", None), 5):
            self.add(i, service=service, text="status")
        self.contacts.return_value["user@example.invalid"] = "Example Person"
        self.add(10, chat=3, handle_id=2, text="Email only")
        self.assertEqual(self.read("recent"), self.read("recent", service="imessage"))
        named = self.read("recent", service="sms", contact="Example")["messages"]
        self.assertEqual([m["id"] for m in named], [3, 2, 1])
        self.assertEqual(named[1]["sender_name"], "Example Person")
        self.assertEqual(named[2]["text"], "[sensitive message hidden]")
        self.assertEqual(self.read("recent", service="sms")["messages"][0]["id"], 2)
        for op, kwargs, ids in [
            ("recent", {"sms_address": "+12025550123"}, [3, 2, 1]),
            ("search", {"query": "status"}, [3, 2]),
            ("history", {"chat_id": 1, "before_id": 3}, [2, 1]),
            ("unread", {}, [2, 1]),
        ]:
            rows = self.read(op, service="sms", **kwargs)["messages"]
            self.assertEqual([m["id"] for m in rows], ids)
            self.assertTrue(all(m["service"] == "sms" for m in rows))
        self.assertEqual(self.read("history", service="sms", chat_id=1, before_id=4),
                         {"error": "invalid_arguments"})
        self.assertEqual([c["id"] for c in self.read("list", service="sms")["chats"]], [1])
        preview = self.read("conversations", service="sms")["chats"][0]["preview"]
        self.assertEqual((preview["id"], preview["service"], preview["send_status"]), (3, "sms", "sent"))
        self.assertEqual(self.read("search", service="sms", query="123456")["messages"], [])
        default = self.read("recent", chat_id=1)["messages"]
        self.assertEqual([m["id"] for m in default], [4])
        self.assertFalse({"service", "send_status"} & default[0].keys())

    def test_sms_attributed_body_fallback_and_unreadable_reasons(self):
        question = "Please choose an option to continue."
        self.add(1, service="SMS", text="\ufffc \n", attributedBody=_styled_archive(question))
        self.add(2, service="SMS", text="verification code 123456", attributedBody=_archive("fallback"))
        self.add(3, service="SMS", text=None, attributedBody=b"unknown format")
        self.add(4, service="SMS", text=None, attributedBody=_archive("truncated")[:-1])
        self.add(5, service="SMS", text=None, attributedBody=_styled_archive("passcode 321654", True))
        self.add(6, service="SMS", text=None, attributedBody=_archive("\ufffc"))
        self.add(7, service="SMS", text="valid", attributedBody=_archive("fallback"))
        self.conn.execute("UPDATE message SET text=CAST(x'61FF62' AS TEXT) WHERE ROWID=7")
        before = self.db.read_bytes()
        for op, args in (("history", {"chat_id": 1}), ("unread", {}), ("recent", {"limit": 10})):
            page = self.read(op, service="sms", **args)
            items = page["messages"]
            self.assertEqual([item.get("text_status") for item in items], [
                "parse_error", "unsupported_content", "sensitive_redaction", "parse_error",
                "unsupported_content", "sensitive_redaction", None])
            self.assertEqual(items[-1]["text"], question)
            for row in items[:-1]:
                expected = ("[sensitive message hidden]" if row["text_status"] == "sensitive_redaction"
                            else "[no displayable text]")
                self.assertEqual(row["text"], expected)
            for hidden in ("123456", "321654", "fallback", "unknown format", "custom"):
                self.assertNotIn(hidden, str(page))
        preview = self.read("conversations", service="sms")["chats"][0]["preview"]
        self.assertEqual(preview["text_status"], "parse_error")
        for token in ("123456", "321654", "fallback", "custom", "displayable", "unknown format"):
            self.assertEqual(self.read("search", service="sms", query=token)["messages"], [])
        self.assertEqual(self.read("search", service="sms", query="option")["messages"][0]["id"], 1)
        self.assertEqual(before, self.db.read_bytes())

    def test_sms_ambiguous_or_inconsistent_address_never_falls_back(self):
        self.add(1, service="SMS")
        self.conn.execute("INSERT INTO chat VALUES (4,'SMS;-;+12025550123',45,'+12025550123',NULL)")
        self.add(2, chat=4, service="SMS")
        args = {"service": "sms", "sms_address": "+12025550123"}
        result = self.read("recent", **args)
        self.assertEqual(result["resolution"], "ambiguous")
        self.assertEqual([c["id"] for c in result["candidates"]], [1, 4])
        self.assertEqual(result["messages"], [])
        self.assertNotIn("+12025550123", str(result))
        self.conn.execute("INSERT INTO handle VALUES (4,'+12025550124','omit')")
        self.conn.execute("INSERT INTO chat_handle_join VALUES (4,4)")
        self.assertEqual(self.read("recent", **args)["resolution"], "incomplete")

    def test_sms_status_never_infers_delivery_from_is_sent(self):
        self.conn.execute("ALTER TABLE message ADD COLUMN date_delivered INTEGER")
        self.add(1, service="SMS", is_from_me=1, is_sent=1, date_delivered=2)
        self.add(2, service="SMS", is_from_me=1, is_sent=1)
        self.add(3, service="SMS", is_from_me=1, is_sent=1, error=None)
        def statuses():
            return [m["send_status"] for m in self.read("recent", service="sms", chat_id=1)["messages"]]
        self.assertEqual(statuses(), ["unknown", "sent", "delivered"])
        self.conn.execute("ALTER TABLE message DROP COLUMN error")
        self.assertEqual(statuses(), ["unknown", "unknown", "unknown"])

    def test_sms_invalid_routing_never_opens_database(self):
        with patch("sqlite3.connect") as connect:
            for service in ["SMS", "any", "rcs", True, None, [], 1]:
                self.assertEqual(self.read("recent", service=service), {"error": "invalid_arguments"})
            for address in ["123", "1234567", "1234\n", "１２３４", "+123456", "foo@example.invalid",
                            "+01234567", "+1234567890123456", "…5551", 12345, None, []]:
                self.assertEqual(self.read("recent", service="sms", sms_address=address),
                                 {"error": "invalid_arguments"})
            for op, kwargs in [("recent", {}), ("recent", {"service": "imessage"}),
                               ("recent", {"service": "sms", "contact": "Alex"}),
                               ("recent", {"service": "sms", "chat_id": 1}),
                               ("conversations", {"service": "sms"}), ("list", {"service": "sms"})]:
                self.assertEqual(self.read(op, sms_address="0123", **kwargs), {"error": "invalid_arguments"})
            connect.assert_not_called()

    def test_sender_peer_group_direction_and_masks(self):
        self.add(1)
        self.add(2, chat=2, handle_id=2)
        self.add(3, chat=3, handle_id=1, is_from_me=1, is_sent=1)
        self.add(4, chat=None)
        result = self.read("recent", direction="both", limit=5)
        self.resolve.assert_called_once_with(["+12025550123", "user@example.invalid"], self.resources, None)
        self.assertFalse(result["truncated"])
        unlinked, outgoing, group, direct = result["messages"]
        self.assertNotIn("chat_id", unlinked)
        self.assertTrue(outgoing["from_me"])
        self.assertFalse({"sender", "sender_name", "unread"} & outgoing.keys())
        self.assertEqual(outgoing["chat_name"], "Email Person")
        self.assertEqual(outgoing["peer"], "[email]")
        self.assertEqual(group["chat_id"], 2)
        self.assertEqual(group["chat_name"], "Team")
        self.assertEqual(group["sender_name"], "Email Person")
        self.assertEqual(group["sender"], "[email]")
        self.assertNotIn("peer", group)
        self.assertEqual(direct["sender_name"], "Example Person")
        self.assertEqual(direct["sender"], "…0123")
        for value in ("+12025550123", "@", "any;", "chat-sample"):
            self.assertNotIn(value, str(result))

    def test_latest_received_filters_before_limit_regardless_of_read_state(self):
        self.add(1, text="older unread")
        self.add(2, chat=2, handle_id=2, text="newer read", is_read=1)
        for mid in range(3, 43):
            self.add(mid, is_from_me=1, is_sent=1)
        self.add(43, is_from_me=1, is_sent=0)
        self.add(44, service="SMS")
        self.add(45, text=None, cache_has_attachments=1)
        self.add(46, associated_message_type=2000)
        before = self.db.read_bytes()
        result = self.read("recent")
        self.assertEqual([r["id"] for r in result["messages"]], [2])
        self.assertTrue(result["truncated"])
        latest = result["messages"][0]
        self.assertEqual(latest["text"], "newer read")
        self.assertFalse(latest["from_me"])
        self.assertFalse(latest["unread"])
        self.assertEqual(latest["sender_name"], "Email Person")
        self.resolve.assert_called_once_with(["user@example.invalid"], self.resources, None)
        for direction, expected in (("received", [2, 1]), ("sent", [42, 41]), ("both", [42, 41])):
            result = self.read("recent", direction=direction, limit=2)
            self.assertEqual([r["id"] for r in result["messages"]], expected)
            self.assertEqual(result["truncated"], direction != "received")
        self.assertEqual(self.db.read_bytes(), before)

    def test_received_does_not_fall_back_to_sent_or_require_unread_metadata(self):
        self.add(1, is_from_me=1, is_sent=1)
        self.assertEqual(self.read("recent"), {"messages": [], "truncated": False})
        self.assertEqual(self.read("conversations", direction="received"), {"chats": [], "truncated": False})
        self.resolve.assert_not_called()
        self.conn.execute("ALTER TABLE message DROP COLUMN is_read")
        self.add(2)
        latest = self.read("recent")["messages"][0]
        self.assertEqual(latest["id"], 2)
        self.assertNotIn("unread", latest)

    def test_named_chat_defaults_to_five_both_ways_and_matches_sender_before_limit(self):
        self.conn.execute("UPDATE chat SET display_name='Misleading Title' WHERE ROWID=1")
        for mid in range(1, 7):
            self.add(mid, text=f"received {mid}", is_read=mid % 2)
        for mid in range(7, 47):
            self.add(mid, text="sent", is_from_me=1, is_sent=1)
        self.add(47, text="received after")
        self.add(48, chat=2, text="group message from same sender")
        self.add(49, chat=3, handle_id=2, text="another direct chat")
        self.add(50, service="SMS")
        self.add(51, handle_id=2, text="incorrect sender in selected thread")
        self.add(52, handle_id=None, text="missing sender")
        self.add(53, chat=1, text="multiple links")
        self.conn.execute("INSERT INTO chat_message_join VALUES (2,53)")
        self.add(54, chat=1, text="outgoing multiple links", is_from_me=1, is_sent=1)
        self.conn.execute("INSERT INTO chat_message_join VALUES (2,54)")
        before = self.db.read_bytes()
        result = self.read("recent", contact="Example")
        self.contacts.assert_called_once_with("Example", self.resources)
        self.assertEqual([r["id"] for r in result["messages"]], [47, 46, 45, 44, 43])
        self.assertTrue(result["truncated"])
        for row in result["messages"]:
            self.assertEqual(row["chat_id"], 1)
            self.assertEqual(row["chat_name"], "Example Person")
            self.assertEqual(row["peer"], "…0123")
            if row["from_me"]:
                self.assertFalse({"sender", "sender_name", "unread"} & row.keys())
            else:
                self.assertEqual(row["sender_name"], "Example Person")
        result = self.read("recent", contact="Example", direction="received", limit=5)
        self.assertEqual([r["id"] for r in result["messages"]], [47, 6, 5, 4, 3])
        self.assertTrue(result["truncated"])
        self.assertNotIn("+12025550123", str(result))
        result = self.read("recent", contact="Example", direction="sent", limit=2)
        self.assertEqual([r["id"] for r in result["messages"]], [46, 45])
        self.assertEqual(self.db.read_bytes(), before)
        self.resolve.assert_not_called()

    def test_recent_chat_id_scope_includes_group_participants_and_never_falls_back(self):
        for mid in range(1, 7):
            self.add(mid, chat=2, handle_id=1 + mid % 2)
        self.add(7, chat=2, is_from_me=1, is_sent=1)
        self.add(8, chat=1)
        self.add(9, chat=2)
        self.conn.execute("INSERT INTO chat_message_join VALUES (1,9)")
        self.assertEqual(self.read("recent", chat_id=99), {"messages": [], "truncated": False})
        self.resolve.assert_not_called()
        result = self.read("recent", chat_id=2)
        self.assertEqual([r["id"] for r in result["messages"]], [7, 6, 5, 4, 3])
        self.assertTrue(all(r["chat_id"] == 2 for r in result["messages"]))
        self.assertEqual([r.get("sender_name") for r in result["messages"][:3]],
                         [None, "Example Person", "Email Person"])
        result = self.read("recent", chat_id=2, direction="received", limit=2)
        self.assertEqual([r["id"] for r in result["messages"]], [6, 5])
        result = self.read("recent", chat_id=2, direction="sent")
        self.assertEqual([r["id"] for r in result["messages"]], [7])
        self.assertFalse(result["truncated"])
        self.contacts.assert_not_called()

    def test_named_contact_uses_full_index_and_both_exact_address_paths(self):
        self.contacts.return_value = {"USER@EXAMPLE.INVALID": "Zoë Example"}
        self.add(1, chat=3, handle_id=2)
        self.add(2, chat=2, handle_id=2)
        self.add(3, chat=1)
        self.conn.execute("UPDATE chat SET display_name='Zoë Example' WHERE ROWID!=3")
        # A match beyond the ordinary list window still participates.
        with patch("bridge.reader.inbox._EVENT_SCAN", 1), patch("bridge.reader.inbox._CHAT_SCAN", 3):
            result = self.read("recent", contact="Zoe\u0308")
        self.assertEqual([r["id"] for r in result["messages"]], [1])
        self.assertEqual(result["messages"][0]["sender_name"], "Zoë Example")
        self.assertNotIn("@", str(result))
        self.conn.execute("DELETE FROM chat_handle_join WHERE chat_id=3")
        self.assertEqual(self.read("recent", contact="Zoë"), result)
        self.conn.execute("INSERT INTO chat_handle_join VALUES (3,2)")
        self.conn.execute("ALTER TABLE chat DROP COLUMN chat_identifier")
        self.assertEqual(self.read("recent", contact="Zoë"), result)
        self.conn.execute("DROP TABLE chat_handle_join")
        self.assertEqual(self.read("recent", contact="Zoë"), {
            "messages": [], "truncated": True, "resolution": "incomplete", "candidates": []})
        self.resolve.assert_not_called()

    def test_named_contact_never_selects_bodies_when_ambiguous_or_unresolved(self):
        self.contacts.return_value = {"+12025550123": "Example Person",
                                      "USER@example.invalid": "Example Other"}
        self.conn.execute("UPDATE chat SET display_name='Example Other'")
        self.add(1, chat=1, service="SMS")
        self.add(2, chat=2, text="same group title and participant")
        self.add(3, chat=3, service="RCS", handle_id=2)
        self.add(4, chat=1, associated_message_type=2000)
        connect = sqlite3.connect
        def metadata_only(*args, **kwargs):
            conn = connect(*args, **kwargs)
            def authorize(action, table, column, schema, trigger):
                if action == sqlite3.SQLITE_READ and column in ("text", "attributedBody"):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            conn.set_authorizer(authorize)
            return conn
        with patch("sqlite3.connect", side_effect=metadata_only):
            self.assertEqual(self.read("recent", contact="Example"), {
                "messages": [], "truncated": False, "resolution": "not_found", "candidates": []})
            self.add(5, chat=1, is_from_me=1, is_sent=1)
            self.add(6, chat=3, handle_id=2)
            candidates = [{"id": 1, "name": "Example Person", "peer": "…0123"},
                          {"id": 3, "name": "Example Other", "peer": "[email]"}]
            self.assertEqual(self.read("recent", contact="Example", direction="received", limit=1), {
                "messages": [], "truncated": False, "resolution": "ambiguous", "candidates": candidates})
            # Two old/new threads with the same peer still require a choice.
            self.contacts.return_value = {"+12025550123": "Example Person"}
            self.conn.execute("INSERT INTO chat VALUES (4,'any;-;+12025550123',45,'+12025550123',NULL)")
            self.add(7, chat=4)
            self.assertEqual(self.read("recent", contact="Example"), {
                "messages": [], "truncated": False, "resolution": "ambiguous",
                "candidates": [candidates[0], dict(candidates[0], id=4)]})
            with patch("bridge.reader.inbox._CHAT_SCAN", 1):
                self.assertEqual(self.read("recent", contact="Example"), {
                    "messages": [], "truncated": True, "resolution": "incomplete", "candidates": []})
            for cid in range(5, 14):
                self.conn.execute("INSERT INTO chat VALUES (?,NULL,45,'+12025550123',NULL)", (cid,))
                self.add(cid + 10, chat=cid)
            self.assertEqual(self.read("recent", contact="Example"), {
                "messages": [], "truncated": True, "resolution": "incomplete", "candidates": []})
        self.resolve.assert_not_called()

    def test_named_contact_lookup_failures_do_not_open_database(self):
        incomplete = {"messages": [], "truncated": True, "resolution": "incomplete", "candidates": []}
        with patch("sqlite3.connect") as connect:
            self.contacts.return_value = {}
            self.assertEqual(self.read("recent", contact="Example"),
                             dict(incomplete, resolution="not_found", truncated=False))
            for value in (None, {"+12025550123": "unsafe@example.invalid"},
                          {"+12025550123": "Unsafe 123"}, {"2025550123": "Example"},
                          {"a@example.test": "One", "A@example.test": "Two"},
                          {f"+120255501{i:02}": "Example" for i in range(11)}):
                self.contacts.return_value = value
                self.assertEqual(self.read("recent", contact="Example"), incomplete)
            self.contacts.side_effect = ValueError("untrusted details")
            self.assertEqual(self.read("recent", contact="Example"), incomplete)
            connect.assert_not_called()
        self.resolve.assert_not_called()

    def test_named_contact_conflicting_direct_chat_links_fail_closed(self):
        self.add(1, chat=1)
        self.add(2, chat=3, handle_id=2)
        # A second eligible direct chat is linked to a different identifier
        # and the same saved handle. The first chat must not win by default.
        self.conn.execute("UPDATE chat_handle_join SET handle_id=1 WHERE chat_id=3")
        self.assertEqual(self.read("recent", contact="Example"), {
            "messages": [], "truncated": True, "resolution": "incomplete", "candidates": []})
        self.resolve.assert_not_called()

    def test_conversations_newest_per_thread_and_group_sender(self):
        self.add(1, text="older direct")
        self.add(2, chat=2, handle_id=2, text="earlier participant")
        self.add(3, chat=3, handle_id=2, text="earlier email")
        self.add(4, text=None, attributedBody=_archive("latest direct"), date=5, is_read=1)
        self.add(5, chat=2, text="other sender, same group", date=5)
        self.add(6, chat=3, is_from_me=1, is_sent=1, text="outgoing")
        self.add(7, chat=3, service="RCS")
        self.add(8, chat=2, text="\ufffc")
        self.add(9, chat=2, associated_message_guid="reaction")
        self.add(10, chat=3, text=None, attributedBody=_archive("attachment"), cache_has_attachments=1)
        self.add(11, chat=None)
        self.add(12, chat=1, text="ambiguous")
        self.conn.execute("INSERT INTO chat_message_join VALUES (2,12)")
        before = self.db.read_bytes()
        result = self.read("conversations")
        self.assertFalse(result["truncated"])
        self.assertEqual([r["id"] for r in result["chats"]], [3, 2, 1])
        self.assertEqual([r["preview"]["id"] for r in result["chats"]], [6, 5, 4])
        outgoing, group, direct = result["chats"]
        self.assertEqual(outgoing["name"], "Email Person")
        self.assertEqual(outgoing["peer"], "[email]")
        self.assertTrue(outgoing["preview"]["from_me"])
        self.assertFalse({"unread", "sender", "sender_name"} & outgoing["preview"].keys())
        self.assertNotIn("unread", outgoing)
        self.assertTrue(group["is_group"])
        self.assertEqual(group["name"], "Team")
        self.assertNotIn("peer", group)
        self.assertTrue(group["unread"])
        self.assertTrue(group["preview"]["unread"])
        self.assertEqual(group["preview"]["sender_name"], "Example Person")
        self.assertEqual(group["preview"]["sender"], "…0123")
        self.assertEqual(direct["name"], "Example Person")
        self.assertFalse(direct["is_group"])
        self.assertEqual(direct["peer"], "…0123")
        self.assertEqual(direct["preview"]["text"], "latest direct")
        self.assertFalse(direct["preview"]["unread"])
        self.assertNotIn("unread", direct)
        for chat in result["chats"]:
            self.assertEqual(chat["last_message_at"], chat["preview"]["sent_at"])
            self.assertFalse({"sender", "sender_name", "text", "from_me"} & chat.keys())
            self.assertFalse({"chat_id", "chat_name", "peer"} & chat["preview"].keys())
        for value in ("+12025550123", "@", "any;", "chat-sample", "earlier", "ambiguous", "attachment"):
            self.assertNotIn(value, str(result))
        self.resolve.assert_called_once_with(["user@example.invalid", "+12025550123"], self.resources, None)
        incoming = self.read("conversations", direction="received")
        self.assertEqual([r["preview"]["id"] for r in incoming["chats"]], [5, 4, 3])
        sent = self.read("conversations", direction="sent")
        self.assertEqual(sent["chats"], [outgoing])
        self.assertEqual(self.db.read_bytes(), before)

    def test_conversation_boundaries_ties_and_truncation(self):
        self.add(1, chat=3, handle_id=2)
        for mid in range(2, 31):
            self.add(mid, date=5)
        page = self.read("conversations", limit=2)
        self.assertEqual([r["preview"]["id"] for r in page["chats"]], [30, 1])
        self.assertFalse(page["truncated"])
        self.assertEqual(self.read("conversations", limit=1),
                         {"chats": page["chats"][:1], "truncated": True})
        with patch("bridge.reader.inbox._EVENT_SCAN", 3):
            self.assertEqual(self.read("conversations", limit=2),
                             {"chats": page["chats"][:1], "truncated": True})
        self.conn.execute("DELETE FROM chat_message_join WHERE chat_id=3")
        self.assertEqual(self.read("conversations", limit=1),
                         {"chats": page["chats"][:1], "truncated": False})
        self.conn.execute("DROP TABLE chat_message_join")
        self.assertEqual(self.read("conversations"), {"error": "read_failed"})

    def test_conversation_preview_redaction_and_distinct_chat_ids(self):
        # Same contact, distinct chat IDs and a group containing that contact.
        self.conn.execute("INSERT INTO chat VALUES (4,'any;-;+12025550123',45,'+12025550123',NULL)")
        self.add(1, text="a" * 240)
        self.add(2, chat=4, text="🌿" * 241)
        self.add(3, chat=2, text="b" * 300 + " verification code 123456")
        chats = self.read("conversations")["chats"]
        self.assertEqual([r["id"] for r in chats], [2, 4, 1])
        self.assertEqual([r["preview"]["text"] for r in chats],
                         ["[sensitive message hidden]", "🌿" * 239 + "…", "a" * 240])
        self.assertNotIn("123456", str(chats))
        self.resolve.return_value = ({}, set())
        unnamed = self.read("conversations")["chats"][1]
        self.assertNotIn("name", unnamed)
        self.assertNotIn("sender_name", unnamed["preview"])
        self.assertEqual(unnamed["preview"]["sender"], "…0123")

    def test_conversation_default_limits_and_byte_budget(self):
        for mid in range(10, 31):
            self.conn.execute("INSERT INTO chat VALUES (?, 'any;+;sample', 43, NULL, ?)", (mid, "🌿" * 128))
            self.add(mid, chat=mid, text="🌿" * 240)
        self.assertEqual(len(self.read("conversations")["chats"]), 5)
        result = self.read("conversations", limit=20)
        self.assertLess(len(result["chats"]), 20)
        self.assertTrue(result["chats"])
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), 30 * 1024)

    def test_unread_scoped_read_only_no_fallback(self):
        self.add(1)
        self.add(2, chat=2)
        self.add(3, is_read=1)
        self.add(4, is_from_me=1, is_sent=1)
        before = self.db.read_bytes()
        self.assertEqual([r["id"] for r in self.read("unread")["messages"]], [2, 1])
        messages = self.read("unread", chat_id=1)["messages"]
        self.assertEqual([r["id"] for r in messages], [1])
        self.assertIs(messages[0]["unread"], True)
        self.assertEqual(self.db.read_bytes(), before)
        self.conn.execute("ALTER TABLE message DROP COLUMN is_read")
        self.assertEqual(self.read("unread"), {"error": "read_failed"})

    def test_only_finished_imessage_texts_even_in_unified_chats(self):
        self.add(1)
        for n, service in enumerate(["SMS", "RCS", "imessage", "iMessage ", None], 2):
            self.add(n, service=service)
        for n, col in enumerate(["is_system_message", "is_service_message", "item_type",
                                 "associated_message_type", "date_retracted", "is_draft",
                                 "error", "schedule_state", "is_spam", "is_deleted"], 10):
            self.add(n, **{col: 1})
        self.add(20, associated_message_guid="reaction")
        self.add(21, is_from_me=1)
        self.add(22, is_finished=0)
        self.add(23, text=None, attributedBody=_archive("fixture"), cache_has_attachments=1)
        self.add(24, text=" \ufffc\n")
        self.add(25, text="x" * 65537)
        self.add(26, chat=2, service="SMS")
        for op, args in (("recent", {}), ("history", {"chat_id": 1}), ("unread", {}),
                         ("search", {"query": "fixture"})):
            result = self.read(op, **args)
            self.assertEqual([r["id"] for r in result["messages"]], [1])
        self.assertEqual([r["id"] for r in self.read("list")["chats"]], [1])

    def test_history_cursor_scope_and_tie_order(self):
        self.add(10, date=1)
        self.add(3, date=2)
        self.add(4, date=2)
        self.add(5, chat=2)
        self.add(6, service="SMS")
        result = self.read("history", chat_id=1, limit=1)
        self.assertEqual([r["id"] for r in result["messages"]], [4])
        self.assertTrue(result["truncated"])
        result = self.read("history", chat_id=1, before_id=4)
        self.assertEqual([r["id"] for r in result["messages"]], [3, 10])
        self.assertFalse(result["truncated"])
        for cursor in (5, 6, 123):
            self.assertEqual(self.read("history", chat_id=1, before_id=cursor), {"error": "invalid_arguments"})

    def test_visible_literal_casefold_search_and_redaction(self):
        self.add(1, text="100%_")
        self.add(2, text=None, attributedBody=_archive("Straße café"))
        self.add(3, text="code 123456 Straße")
        self.add(4, text="x" * 1500 + "Straße")
        self.add(5, chat=2, text="Straße")
        self.add(6, text="password here")
        self.assertEqual([r["id"] for r in self.read("search", query="%_")["messages"]], [1])
        self.assertEqual(self.read("search", query="password")["messages"], [])
        result = self.read("search", query="STRASSE", chat_id=1)
        self.assertEqual([r["text"] for r in result["messages"]], ["Straße café"])
        self.assertEqual(len(self.read("search", query="cafe\u0301")["messages"]), 1)
        self.assertNotIn("123456", str(self.read("history", chat_id=1)))
        with patch("bridge.reader.inbox._SEARCH_SCAN", 3):
            self.assertEqual(self.read("search", query="%_"), {"messages": [], "truncated": True})

    def test_chat_list_and_exact_filter_without_reading_bodies(self):
        self.add(1)
        self.add(2, chat=2, is_read=1)
        self.add(3, chat=3, handle_id=2)
        self.add(4, is_read=1)
        connect = sqlite3.connect

        def traced(path, **kwargs):
            self.assertEqual(path, self.db.as_uri() + "?mode=ro")
            self.assertTrue(kwargs["uri"])
            conn = connect(path, **kwargs)
            def authorize(action, table, column, schema, trigger):
                if action == sqlite3.SQLITE_READ and column in ("text", "attributedBody", "account", "private"):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            conn.set_authorizer(authorize)
            return conn

        with patch("sqlite3.connect", side_effect=traced):
            chats = self.read("list")["chats"]
        self.assertEqual([r["id"] for r in chats], [1, 3, 2])
        self.assertTrue(chats[0]["unread"])
        self.assertTrue(chats[-1]["is_group"])
        self.assertNotIn("peer", chats[-1])
        self.assertEqual(self.read("list", match="0123")["chats"], [])
        self.assertEqual(self.read("list", match="+12025550123")["chats"], [chats[0]])
        self.assertEqual(self.read("list", match="TEAM")["chats"], [chats[2]])
        self.resolve.return_value = ({}, {"+12025550123"})
        self.assertEqual([r["id"] for r in self.read("list", match="Example")["chats"]], [1])

    def test_name_match_beyond_twenty_and_bounded_handles(self):
        for n in range(10, 40):
            addr = f"+120255501{n}"
            self.conn.execute("INSERT INTO chat VALUES (?,?,45,?,NULL)", (n, "any;-;" + addr, addr))
            self.add(n, chat=n)
        self.resolve.return_value = ({"+12025550110": "Earlier"}, {"+12025550110"})
        result = self.read("list", match="Earl", limit=1)
        self.assertEqual([row["id"] for row in result["chats"]], [10])
        self.assertEqual(result["chats"][0]["name"], "Earlier")
        self.assertEqual(len(self.resolve.call_args.args[0]), 20)

    def test_untrusted_names_and_ambiguous_links(self):
        self.add(1)
        self.conn.execute("UPDATE chat SET display_name='secret@example.invalid'")
        self.resolve.return_value = ({"+12025550123": "Misleading 123"}, set())
        self.assertNotIn("name", self.read("list")["chats"][0])
        self.conn.execute("INSERT INTO chat_message_join VALUES (2,1)")
        row = self.read("recent")["messages"][0]
        self.assertFalse({"chat_id", "peer", "chat_name", "sender_name"} & row.keys())
        self.assertEqual(row["sender"], "…0123")

    def test_default_limits_and_byte_budget(self):
        for mid in range(1, 22):
            self.add(mid)
        self.assertEqual(len(self.read("recent")["messages"]), 1)
        self.assertEqual(len(self.read("unread")["messages"]), 10)
        self.conn.execute("UPDATE message SET text=?", ("🌿" * 1501,))
        result = self.read("recent", limit=20)
        self.assertTrue(result["truncated"])
        self.assertTrue(result["messages"])
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), 30*1024)

    def test_invalid_arguments_do_not_open_database(self):
        with patch("sqlite3.connect") as connect:
            for op, args in (("unknown", {}), ("recent", None), ("list", {"match": " "}),
                             ("recent", {"chat_id": 0}), ("recent", {"chat_id": True}),
                             ("recent", {"chat_id": 2**53}), ("recent", {"limit": True}),
                             ("recent", {"contact": "Example", "chat_id": 1}),
                             ("recent", {"contact": "J J"}), ("recent", {"contact": "A-"}),
                             ("recent", {"contact": "A\u0308"}), ("recent", {"contact": "x"*129}),
                             ("recent", {"contact": "Example\n"}), ("recent", {"contact": "Ab1"}),
                             ("recent", {"contact": "a@example.test"}), ("recent", {"contact": "A*B"}),
                             ("recent", {"contact": ""}), ("recent", {"contact": True}),
                             ("conversations", {"contact": "Example"}), ("list", {"contact": "Example"}),
                             ("history", {"contact": "Example", "chat_id": 1}),
                             ("search", {"contact": "Example", "query": "text"}),
                             ("unread", {"contact": "Example"}),
                             ("recent", {"limit": 21}), ("recent", {"limit": 0}),
                             ("recent", {"direction": "SENT"}), ("recent", {"direction": None}),
                             ("recent", {"direction": False}), ("recent", {"direction": "received "}),
                             ("conversations", {"direction": "inbound"}), ("conversations", {"direction": []}),
                             ("conversations", {"chat_id": 1}), ("conversations", {"limit": False}),
                             ("conversations", {"limit": 0}), ("conversations", {"limit": 21}),
                             ("list", {"direction": "sent"}), ("unread", {"direction": "both"}),
                             ("unread", {"chat_id": 0}), ("history", {}), ("history", {"chat_id": 1.0}),
                             ("history", {"chat_id": 1, "before_id": 2**53}),
                             ("search", {}), ("search", {"query": "\n"}),
                             ("search", {"query": "x" * 129}), ("search", {"query": ""})):
                self.assertEqual(inbox(self.db, "inbox_" + op, args, self.resources),
                                 {"error": "invalid_arguments"})
            connect.assert_not_called()
        self.contacts.assert_not_called()
        self.resolve.assert_not_called()
