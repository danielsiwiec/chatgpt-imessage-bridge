"""Offline inbox resolution against synthetic responses only."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from bridge.reader import inbox_names


_RESOURCES = Path("/Synthetic.app/Contents/Resources")
_PHONE = "+12025550100"
_EMAIL = "Jo@example.test"
_NAME = "Jo Díaz"
_EMPTY = ({}, set())


def _reply(value, code=0):
    return subprocess.CompletedProcess([], code, value if type(value) is bytes else json.dumps(value).encode())


class InboxNames(unittest.TestCase):
    def setUp(self):
        self.run = self.enterContext(patch("bridge.reader.inbox_names.subprocess.run"))
        self.run.return_value = _reply({"error": "contacts_unavailable"}, 1)

    def test_exact_contact_query_uses_only_private_pipe(self):
        self.run.return_value = _reply({"matched": [_PHONE, _EMAIL], "names": {_PHONE: _NAME, _EMAIL: _NAME}})
        names = inbox_names.contact_names("Jo Di", _RESOURCES)
        self.assertEqual(names, {_PHONE: _NAME, _EMAIL.lower(): _NAME})
        args, kwargs = self.run.call_args
        self.assertEqual(args, (["/Synthetic.app/Contents/MacOS/MessageBridge", "--resolve-contact"],))
        self.assertEqual(json.loads(kwargs["input"]), {"handles": [], "match": "Jo Di"})
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stdout"], subprocess.PIPE)
        self.assertLessEqual(kwargs["timeout"], 2.0)

    def test_incomplete_contact_results_never_fall_back(self):
        too_many = {f"+120255501{i:02}":_NAME for i in range(11)}
        for response in (
            {"names":{_PHONE:_NAME},"matched":[_PHONE,_EMAIL]},
            {"names":{_EMAIL:_NAME},"matched":[_PHONE]},
            {"names":{_PHONE:"Other"},"matched":[_PHONE]},
            {"names":{_PHONE:"Jo 987"},"matched":[_PHONE]},
            {"names":too_many,"matched":list(too_many)},
            {"names":{},"matched":[],"extra":"x"},
            {"names":{_EMAIL:_NAME,_EMAIL.lower():_NAME},"matched":[_EMAIL,_EMAIL.lower()]},
            {"error":"contacts_unavailable"}, b'{"names":{},"names":{},"matched":[]}'):
            self.run.return_value = _reply(response)
            with self.assertRaises(ValueError):
                inbox_names.contact_names("Jo", _RESOURCES)
        self.run.side_effect = subprocess.TimeoutExpired("sensitive", 2)
        with self.assertRaises(ValueError):
            inbox_names.contact_names("Jo", _RESOURCES)

    def test_thread_candidates_are_separate_from_strict_new_recipients(self):
        self.run.return_value = _reply({"matched":[_EMAIL],"names":{_EMAIL:_NAME}})
        self.assertEqual(inbox_names.contact_names("Jo",_RESOURCES,thread_candidates=True),
                         {_EMAIL.lower():_NAME})
        self.assertEqual(self.run.call_args.args[0][-1],"--thread-candidates")
        self.assertEqual(inbox_names.contact_names("Jo",_RESOURCES,sending=True),{_EMAIL:_NAME})
        self.assertEqual(self.run.call_args.args[0][-1],"--resolve-recipient")
        with self.assertRaises(ValueError):
            inbox_names.contact_names("Jo",_RESOURCES,sending=True,thread_candidates=True)

    def test_empty_contact_result_and_invalid_query(self):
        for key in (None, "A", _PHONE, _EMAIL, "Jo*", "Jo\n", "A B"):
            with self.assertRaises(ValueError):
                inbox_names.contact_names(key, _RESOURCES)
        self.run.assert_not_called()
        self.run.return_value = _reply({"matched":[],"names":{}})
        self.assertEqual(inbox_names.contact_names("Jo", _RESOURCES), {})

    def test_one_batch_private_input_and_exact_keys(self):
        self.run.return_value = _reply({
            "names": {_PHONE: " Jo Díaz ", _EMAIL.lower(): _NAME, "other@example.test": "Unrelated"},
            "matched": [],
        })
        with patch.dict("os.environ", {"PRIVATE_TEST": "sensitive"}):
            names, matched = inbox_names.resolve([_PHONE, _PHONE, _EMAIL, _EMAIL.lower()], _RESOURCES)
        self.assertEqual((names, matched), ({_PHONE: _NAME, _EMAIL: _NAME}, set()))
        self.run.assert_called_once()
        args, kwargs = self.run.call_args
        self.assertEqual(args, (["/Synthetic.app/Contents/MacOS/MessageBridge", "--resolve-batch"],))
        self.assertEqual(json.loads(kwargs["input"]), {"handles": [_PHONE, _EMAIL]})
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stdout"], subprocess.PIPE)
        self.assertLessEqual(kwargs["timeout"], 2.0)
        self.assertNotIn("PRIVATE_TEST", kwargs["env"])

    def test_cap_and_drop_invalid_candidates(self):
        handles = [f"+120255501{i:02}" for i in range(25)]
        invalid = ["2025550100", "+0123456789", "+1 (202) 555-0100", "abc", "a..b@example.test",
                   "a@-b.test", "a@example.test\n", "A" * 65 + "@example.test", None, {}, False]
        self.assertEqual(inbox_names.resolve(invalid, _RESOURCES), _EMPTY)
        self.run.assert_not_called()
        self.run.return_value = _reply({"names": {}, "matched": []})
        inbox_names.resolve(invalid + handles, _RESOURCES)
        self.assertEqual(json.loads(self.run.call_args.kwargs["input"]), {"handles": handles[:20]})

    def test_match_can_add_names_and_unresolved_handles(self):
        self.run.return_value = _reply({"names": {_EMAIL: _NAME}, "matched": [_EMAIL, _PHONE, "bad"]})
        self.assertEqual(inbox_names.resolve([], _RESOURCES, match="Jo Di"),
                         ({_EMAIL: _NAME}, {_PHONE, _EMAIL}))
        self.assertEqual(json.loads(self.run.call_args.kwargs["input"]), {"handles": [], "match": "Jo Di"})
        self.assertEqual(inbox_names.resolve([_PHONE], _RESOURCES), _EMPTY)
        self.assertEqual(inbox_names.resolve([], _RESOURCES, match=_EMAIL), ({_EMAIL: _NAME}, {_EMAIL}))

    def test_decline_ambiguity_and_unsafe_names(self):
        for raw in ("", " ", "A" * 129, "Jo\nKim", "Jo\u2067Kim", "Jo\u2028Kim",
                    "Jo １２３", _EMAIL, _PHONE, None, 123, {}):
            self.run.return_value = _reply({"names": {_PHONE: raw, _EMAIL: _NAME}, "matched": []})
            self.assertEqual(inbox_names.resolve([_PHONE, _EMAIL], _RESOURCES), ({_EMAIL: _NAME}, set()))
        for other, expected in (("Other", {}), (_NAME, {_EMAIL: _NAME})):
            self.run.return_value = _reply({
                "names": {_EMAIL: _NAME, _EMAIL.lower(): other}, "matched": [_EMAIL.lower()]
            })
            self.assertEqual(inbox_names.resolve([_EMAIL], _RESOURCES, match="Jo")[0], expected)

    def test_malformed_replies_and_timeouts_fail_closed(self):
        for reply in (_reply(b"not json"), _reply(b'{"names":{},"names":{},"matched":[]}'),
                      _reply({"names": {_PHONE: _NAME}, "matched": []}, 1),
                      _reply({"error": "wrong_machine"}), _reply({"names": {_PHONE: _NAME}}),
                      _reply({"names": [], "matched": []}), _reply({"names": {}, "matched": [_PHONE]*21}),
                      _reply(b" " * 65536 + b'{"names":{},"matched":[]}')):
            self.run.return_value = reply
            self.assertEqual(inbox_names.resolve([_PHONE], _RESOURCES), _EMPTY)
        self.run.side_effect = subprocess.TimeoutExpired("private data", 2)
        output = StringIO()
        with redirect_stderr(output), redirect_stdout(output):
            self.assertEqual(inbox_names.resolve([_PHONE], _RESOURCES), _EMPTY)
        self.assertEqual(output.getvalue(), "")

    def test_invalid_filter_never_invokes_helper(self):
        for value in ("", "J", "*", "Jo\nKim", "Jo\u2067Kim", "a" * 129, [], 123):
            self.assertEqual(inbox_names.resolve([_PHONE], _RESOURCES, match=value), _EMPTY)
        self.run.assert_not_called()

    def test_unavailable_helper_never_tries_another_lookup(self):
        self.assertEqual(inbox_names.resolve([_PHONE], _RESOURCES), _EMPTY)
        self.run.assert_called_once()
        self.run.reset_mock()
        self.run.side_effect = FileNotFoundError
        self.assertEqual(inbox_names.resolve([_PHONE], _RESOURCES), _EMPTY)
        self.run.assert_called_once()
