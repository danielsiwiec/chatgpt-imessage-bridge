"""Synthetic tests only. No app launch or calls to macOS services."""

import argparse
import base64
from contextlib import redirect_stderr
from io import StringIO
import subprocess
import json
from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

import manage


class SetupTests(unittest.TestCase):
    site = "https://example.chatgpt.site"

    def test_origin(self):
        self.assertEqual(manage.origin(self.site), self.site)
        nested = "https://example.workspace.chatgpt.site"
        self.assertEqual(manage.origin(nested), nested)
        for bad in ("http://example.chatgpt.site", "https://user@example.chatgpt.site",
                    "https://-example.chatgpt.site", "https://chatgpt.site", "https://example.invalid",
                    self.site + ".evil.test", self.site + ":8443", self.site + "/", self.site + "#fragment",
                    self.site + "?q=1", self.site + "\n"):
            with self.subTest(bad=bad), self.assertRaises(argparse.ArgumentTypeError):
                manage.origin(bad)

    def test_sms_requires_explicit_sending_and_one_mode(self):
        install = ["install", self.site]
        code = ["--sms-short-code", "00000"]
        for flags in ([], ["--allow-send"]):
            args = manage.parse_args(install + flags)
            self.assertFalse(args.allow_sms)
            self.assertIsNone(args.sms_short_code)
        args = manage.parse_args(install + ["--allow-send", "--allow-sms"])
        self.assertTrue(args.allow_sms)
        self.assertIsNone(args.sms_short_code)
        args = manage.parse_args(install + ["--allow-send"] + code)
        self.assertTrue(args.allow_send)
        self.assertFalse(args.allow_sms)
        self.assertEqual(args.sms_short_code, "00000")
        for flags in (code, ["--allow-send"] + code * 2, ["--allow"] + code,
                      ["--allow-sms"], ["--allow-send", "--allow-sms"] + code,
                      ["--allow-send"] + code + ["--allow-sms"], ["--allow-send", "--allow-sm"]):
            with self.subTest(flags=flags), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                manage.parse_args(install + flags)

    def test_sms_short_code_is_five_ascii_digits(self):
        for bad in (None, 0, "", "0000", "000000", "+00000", " 00000", "00000\n",
                    "00 00", "0000X", "０0000", "٠٠٠٠٠", "00000,00000"):
            with self.subTest(bad=bad), self.assertRaises(argparse.ArgumentTypeError):
                manage.parse_sms_short_code(bad)

    def test_sms_setting_in_signed_resources_only_when_selected(self):
        for flags in ([], ["--allow-send"], ["--allow-send", "--allow-sms"],
                      ["--allow-send", "--sms-short-code", "00000"]):
            args = manage.parse_args(["install", self.site] + flags)
            with self.subTest(flags=flags), tempfile.TemporaryDirectory() as directory, \
                    patch.object(manage.subprocess, "run"):
                app = manage.build(Path(directory), UUID(int=0), 0, args.origin,
                                   args.allow_send, args.sms_short_code, allow_sms=args.allow_sms)
                resources = app / "Contents/Resources"
                self.assertEqual((resources / "allow-send").read_text().strip(),
                                 "1" if args.allow_send else "0")
                setting = resources / "sms-short-code"
                if "--sms-short-code" in flags:
                    self.assertEqual(setting.read_bytes(), b"00000\n")
                else:
                    self.assertFalse(setting.exists())
                general = resources / "allow-sms"
                if "--allow-sms" in flags:
                    self.assertEqual(general.read_bytes(), b"1\n")
                else:
                    self.assertFalse(general.exists())

    def test_build_rejects_conflicting_sms_settings(self):
        for sending, code, general in ((False, "00000", False), (False, None, True), (True, "00000", True)):
            with self.subTest(sending=sending, code=code, general=general), \
                    tempfile.TemporaryDirectory() as directory, self.assertRaises(SystemExit):
                manage.build(Path(directory), UUID(int=0), 0, self.site, sending, code, allow_sms=general)

    def test_device_record(self):
        first, second = manage.make_device(), manage.make_device()
        self.assertEqual(set(first), {"device", "key"})
        self.assertEqual(UUID(first["device"]).version, 4)
        self.assertEqual(len(base64.b64decode(first["key"], validate=True)), 32)
        self.assertNotEqual(first["key"], second["key"])

    def test_device_command_requires_a_pipe(self):
        command = [manage.ROOT / "scripts/bridge", "generate-device"]
        result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"pipe directly", result.stderr.lower())
        data = json.loads(subprocess.check_output(command))
        self.assertEqual(set(data), {"device", "key"})

    def test_enrollment_is_bound_to_site(self):
        data = dict(manage.make_device(), owner="fixture", token="synthetic", origin=self.site)
        raw = manage.decode_enrollment(data, self.site)
        self.assertEqual(set(json.loads(raw)), {"device", "key", "owner", "token"})
        for invalid in (dict(data, origin="https://other.chatgpt.site"), dict(data, extra="extra"),
                        dict(data, token=None), {}, []):
            with self.assertRaises(SystemExit):
                manage.decode_enrollment(invalid, self.site)

    def test_job_has_only_fixed_arguments(self):
        job = manage.job()
        self.assertEqual(job["ProgramArguments"], [str(manage.BINARY), "--agent"])
        self.assertTrue(job["RunAtLoad"] and job["KeepAlive"])
        self.assertNotIn("EnvironmentVariables", job)

    def test_stop_leaves_unrecognized_job_alone(self):
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "test.plist"
            with patch.object(manage, "AGENT", file), patch.object(manage, "loaded", return_value=False):
                file.write_bytes(plistlib.dumps({"Label": "unrelated"}))
                with self.assertRaises(SystemExit):
                    manage.stop()
                self.assertTrue(file.exists())
                file.write_bytes(plistlib.dumps(manage.job()))
                self.assertTrue(manage.known_job())

    def test_bundle_identity(self):
        info = plistlib.loads((manage.SOURCE / "Info.plist").read_bytes())
        self.assertEqual(info["CFBundleIdentifier"], manage.LABEL)
        self.assertEqual(info["CFBundleExecutable"], manage.BINARY.name)
        self.assertEqual(info["CFBundleDisplayName"] + ".app", manage.BUNDLE)
