"""One-request child of the bundled Swift launcher. No network or credentials."""

import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
from uuid import UUID


def enrolled(resources):
    if not os.getuid() or os.getuid() != os.geteuid():
        return False
    if (resources / "host-uid").read_text().strip() != str(os.getuid()):
        return False
    info = plistlib.loads(subprocess.check_output(
        ["/usr/sbin/system_profiler", "SPHardwareDataType", "-xml"],
        timeout=2, stderr=subprocess.DEVNULL, env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"}
    ))
    return UUID(info[0]["_items"][0]["platform_UUID"]) == UUID((resources / "host-uuid").read_text().strip())


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def request(payload, db, resources):
    """Dispatch one bounded request. All data paths are chosen locally."""
    invalid = {"error": "invalid_arguments"}
    if len(payload) > 4096:
        return invalid
    try:
        req = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        return invalid
    if type(req) is not dict or set(req) != {"op", "args"}:
        return invalid
    op, args = req["op"], req["args"]
    if type(op) is not str or type(args) is not dict:
        return invalid
    try:
        if op == "status" and not args:
            if __package__:
                from .database import status
            else:
                from database import status
            return status(db)
        if op == "await_reply":
            if __package__:
                from .await_reply import await_reply
            else:
                from await_reply import await_reply
            return await_reply(db, args, resources)
        if op == "attachment_chunk":
            if __package__:
                from .attachments import attachment_chunk
            else:
                from attachments import attachment_chunk
            return attachment_chunk(db, args)
        if op == "attachment_receipt":
            if __package__:
                from .attachment_receipt import attachment_receipt
            else:
                from attachment_receipt import attachment_receipt
            return attachment_receipt(db, args)
        if op == "sms_receipt":
            if __package__:
                from .sms_receipt import sms_receipt
            else:
                from sms_receipt import sms_receipt
            return sms_receipt(db, args)
        if op == "send_route":
            if __package__:
                from .send_route import route
            else:
                from send_route import route
            return route(db, args, resources)
        if op.startswith("inbox_"):
            if __package__:
                from .inbox import inbox
            else:
                from inbox import inbox
            return inbox(db, op, args, resources)
    except ImportError:
        return {"error": "reader_setup_failed"}
    except Exception:
        return {"error": "unverified_route" if op == "send_route" else "read_failed"}
    return invalid


def main():
    resources = Path(__file__).resolve().parent
    try:
        if not sys.flags.isolated or not sys.flags.no_site or not enrolled(resources):
            return {"error": "wrong_machine"}
    except subprocess.TimeoutExpired:
        return {"error": "identity_timeout"}
    except Exception:
        return {"error": "identity_check_failed"}
    # Isolated mode removes the script directory from the module search path.
    sys.path.insert(0, str(resources))
    return request(sys.stdin.buffer.read(4097), Path.home() / "Library/Messages/chat.db", resources)


if __name__ == "__main__":
    try:
        print(json.dumps(main(), ensure_ascii=False, allow_nan=False))
    except Exception:
        print('{"error":"reader_setup_failed"}')
