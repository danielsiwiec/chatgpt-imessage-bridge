"""Build and manage a per-user ChatGPT iMessage Bridge installation."""

import argparse
import base64
import getpass
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import uuid
import warnings

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "bridge"
BUNDLE = "ChatGPT iMessage Bridge.app"
LABEL = "local.chatgpt.MessageBridge"
APP = Path.home() / "Applications" / BUNDLE
AGENT = Path.home() / "Library" / "LaunchAgents" / (LABEL + ".plist")
DOMAIN = f"gui/{os.getuid()}"
LAUNCH = "/bin/launchctl"
BINARY = APP / "Contents/MacOS/MessageBridge"
RESOURCES = APP / "Contents/Resources"
FIXTURE = "https://relay.invalid"


def check(condition, message):
    if not condition:
        raise SystemExit(message)


def origin(value):
    # No URL parsing ambiguities, credentials, ports, redirects or arbitrary targets.
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if not re.fullmatch(rf"https://{label}(?:\.{label})?\.chatgpt\.site", value):
        raise argparse.ArgumentTypeError("Expected a private https://<site>.chatgpt.site origin without a path.")
    return value


def parse_sms_short_code(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{5}", value):
        raise argparse.ArgumentTypeError("Expected exactly five ASCII digits for the SMS short code.")
    return value


def verify(app):
    check(app.is_dir() and not app.is_symlink() and app.stat().st_uid == os.getuid(),
          "Install the bridge in this account first.")
    subprocess.run(["/usr/bin/codesign", "--verify", "--strict", app], check=True)
    info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
    check(info["CFBundleIdentifier"] == LABEL and info["CFBundleExecutable"] == "MessageBridge",
          "The installed app does not match this project.")


def build(folder, host, uid, site, sending, sms_short_code=None, *, allow_sms=False):
    settings = {
        "host-uuid": str(host), "host-uid": str(uid), "relay-origin": site,
        "python-path": sys.executable, "allow-send": "1" if sending else "0",
    }
    if allow_sms:
        check(sending, "--allow-sms requires --allow-send.")
        check(sms_short_code is None, "Choose either --allow-sms or --sms-short-code.")
        settings["allow-sms"] = "1"
    elif sms_short_code is not None:
        check(sending, "--sms-short-code requires --allow-send.")
        settings["sms-short-code"] = parse_sms_short_code(sms_short_code)
    app = folder / BUNDLE
    contents = app / "Contents"
    resources = contents / "Resources"
    resources.mkdir(parents=True)
    (contents / "MacOS").mkdir()
    shutil.copyfile(SOURCE / "Info.plist", contents / "Info.plist")
    for file in (SOURCE / "reader").glob("*.py"):
        shutil.copyfile(file, resources / file.name)
    for name, value in settings.items():
        (resources / name).write_text(value + "\n", encoding="utf-8")
    subprocess.run([
        "/usr/bin/xcrun", "--sdk", "macosx", "swiftc", "-parse-as-library", "-O",
        "-target", platform.machine() + "-apple-macosx13.0", "-swift-version", "5",
        "-module-cache-path", folder / "cache", *sorted((SOURCE / "Sources").glob("*.swift")),
        "-o", contents / "MacOS/MessageBridge",
    ], check=True)
    subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", "--timestamp=none", app], check=True)
    verify(app)
    return app


def install(site, sending, sms_short_code=None, *, allow_sms=False):
    check(not os.path.lexists(APP), "An app already exists here. See the upgrade steps before replacing it.")
    check(not os.path.lexists(AGENT) and not loaded(), "Stop the existing login job first.")
    data = subprocess.check_output(["/usr/sbin/system_profiler", "SPHardwareDataType", "-xml"], timeout=15)
    host = uuid.UUID(plistlib.loads(data)[0]["_items"][0]["platform_UUID"])
    APP.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=APP.parent) as folder:
        app = build(Path(folder), host, os.getuid(), site, sending, sms_short_code, allow_sms=allow_sms)
        app.rename(APP)
    print("Installed in ~/Applications. Enable Full Disk Access for the app, then run scripts/bridge permissions.")


def test_build():
    # Never inspect system identity, open the app or create an enrollment.
    with tempfile.TemporaryDirectory() as folder:
        app = build(Path(folder), uuid.UUID(int=0), 0, FIXTURE, False)
        resources = app / "Contents/Resources"
        check((resources / "reader.py").is_file() and (resources / "allow-send").read_text().strip() == "0",
              "Missing reader or unexpected send setting.")
        check(not any((resources / name).exists() for name in ("allow-sms", "sms-short-code")),
              "Unexpected SMS setting.")
    print("Disposable signed app verified.")


def make_device():
    return {"device": str(uuid.uuid4()), "key": base64.b64encode(secrets.token_bytes(32)).decode("ascii")}


def decode_enrollment(data, site):
    check(isinstance(data, dict) and set(data) == {"origin", "owner", "token", "device", "key"}
          and all(isinstance(v, str) for v in data.values()) and data["origin"] == site,
          "Enrollment fields or destination do not match.")
    # Swift validates the complete enrollment before inserting a new Keychain item.
    return json.dumps({k: v for k, v in data.items() if k != "origin"}, ensure_ascii=True).encode()


def enroll(site, piped):
    if piped:
        check(not sys.stdin.isatty(), "Use a private input pipe.")
        value = json.loads(sys.stdin.buffer.read(16385))
    else:
        check(sys.stdin.isatty(), "Use --stdin with a private input pipe.")
        warnings.simplefilter("error", getpass.GetPassWarning)
        print("Verify the destination before continuing:", site)
        device = json.loads(getpass.getpass("BRIDGE_DEVICE JSON (hidden): "))
        check(isinstance(device, dict) and set(device) == {"device", "key"}, "Invalid device record.")
        value = dict(device, origin=site, owner=getpass.getpass("BRIDGE_OWNER (hidden): "),
                     token=getpass.getpass("Site service token (hidden): "))
    subprocess.run([BINARY, "--provision"], input=decode_enrollment(value, site), check=True)
    print("Enrollment stored in Keychain.")


def job():
    return {"Label": LABEL, "ProgramArguments": [str(BINARY), "--agent"], "RunAtLoad": True,
            "KeepAlive": True, "ThrottleInterval": 15, "LimitLoadToSessionType": "Aqua"}


def loaded():
    return subprocess.run([LAUNCH, "print", DOMAIN + "/" + LABEL], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0


def known_job():
    if not os.path.lexists(AGENT):
        return False
    check(not AGENT.is_symlink() and AGENT.is_file() and AGENT.stat().st_uid == os.getuid()
          and plistlib.loads(AGENT.read_bytes()) == job(), "Unexpected login job. Inspect it before continuing.")
    return True


def start():
    subprocess.run([BINARY, "--enrollment-status"], check=True)
    subprocess.run([BINARY, "--check"], check=True)
    if not known_job():
        check(not loaded(), "A different job is already using this label.")
        AGENT.parent.mkdir(parents=True, exist_ok=True)
        with AGENT.open("xb") as file:
            plistlib.dump(job(), file)
    if not loaded():
        subprocess.run([LAUNCH, "bootstrap", DOMAIN, AGENT], check=True)
    print("Login job loaded. Verify the connection from ChatGPT.")


def stop():
    installed = known_job()
    if loaded():
        check(installed, "Unrecognized login job. Inspect it before continuing.")
        subprocess.run([LAUNCH, "bootout", DOMAIN + "/" + LABEL], check=True)
    if installed:
        AGENT.unlink()
    print("Login job removed.")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    setup = subs.add_parser("install", allow_abbrev=False, help="build for the current Mac and account")
    setup.add_argument("origin", type=origin)
    setup.add_argument("--allow-send", action="store_true", help="enable optional Messages automation")
    sms = setup.add_mutually_exclusive_group()
    sms.add_argument("--allow-sms", action="store_true",
                     help="allow SMS to contacts, international numbers and short codes (requires --allow-send)")
    sms.add_argument("--sms-short-code", action="append", type=parse_sms_short_code, metavar="CODE",
                     help="allow SMS to one five-digit short code only (requires --allow-send)")
    subs.add_parser("enroll", help="provision Keychain").add_argument("--stdin", action="store_true")
    for name, help_text in [
        ("generate-device", "write a fresh BRIDGE_DEVICE record to a private pipe"),
        ("permissions", "request Contacts and optionally Messages access"),
        ("start", "run at login and start now"), ("stop", "unload and remove the login job"),
        ("status", "check local permissions and enrollment"), ("forget", "remove enrollment after stopping"),
        ("test-build", "sign and verify a disposable app without running it"),
    ]:
        subs.add_parser(name, help=help_text)
    args = parser.parse_args(argv)
    if args.action == "install" and args.allow_sms and not args.allow_send:
        setup.error("--allow-sms requires --allow-send")
    if args.action == "install" and args.sms_short_code is not None:
        if not args.allow_send:
            setup.error("--sms-short-code requires --allow-send")
        if len(args.sms_short_code) != 1:
            setup.error("configure only one SMS short code")
        args.sms_short_code = args.sms_short_code[0]
    return args


def main():
    args = parse_args()
    os.umask(0o077)
    check(sys.version_info >= (3, 11), "Use Python 3.11 or later.")
    if args.action == "generate-device":
        import stat
        check(stat.S_ISFIFO(os.fstat(sys.stdout.fileno()).st_mode), "Pipe directly to a trusted secret manager.")
        print(json.dumps(make_device(), separators=(",", ":")))
        return
    check(sys.platform == "darwin", "The local app requires macOS.")
    if args.action == "test-build":
        test_build()
        return
    check(os.getuid() == os.geteuid() == os.stat("/dev/console").st_uid and os.getuid() != 0,
          "Use the active desktop account without sudo.")
    if args.action == "install":
        install(args.origin, args.allow_send, args.sms_short_code, allow_sms=args.allow_sms)
        return
    if args.action == "stop":
        stop()
        return
    verify(APP)
    site = origin((RESOURCES / "relay-origin").read_text().strip())
    if args.action == "enroll":
        enroll(site, args.stdin)
    elif args.action == "permissions":
        modes = ["--request-access"]
        if (RESOURCES / "allow-send").read_text().strip() == "1":
            modes.append("--request-messages")
        for mode in modes:
            subprocess.run(["/usr/bin/open", "-n", "-W", APP, "--args", mode], check=True)
    elif args.action == "start":
        start()
    elif args.action == "status":
        print("Login job", "loaded" if loaded() else "unloaded", flush=True)
        enrolled = subprocess.run([BINARY, "--enrollment-status"]).returncode == 0
        subprocess.run([BINARY, "--check"], check=True)
        check(enrolled, "Complete enrollment first.")
    elif args.action == "forget":
        check(not loaded() and not known_job(), "Run scripts/bridge stop before forgetting enrollment.")
        subprocess.run([BINARY, "--forget"], check=True)
        print("Enrollment removed from Keychain.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, TypeError, KeyError, IndexError, OSError, subprocess.SubprocessError,
            plistlib.InvalidFileException, argparse.ArgumentTypeError, EOFError, getpass.GetPassWarning):
        sys.exit("Bridge command failed. Check setup, permissions and input format.")
