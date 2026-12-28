"""Synthetic tests only. No app launch or calls to macOS services."""

import argparse
import base64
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
