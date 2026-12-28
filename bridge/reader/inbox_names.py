"""Resolve names through the signed app’s local Contacts helper."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import unicodedata

_HANDLE = re.compile(
    r"\+[1-9][0-9]{6,14}|[A-Za-z0-9_+.-]{1,64}@"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}"
)


def _handle(value):
    return (type(value) is str and len(value) <= 254 and not value.startswith(".")
            and ".." not in value and ".@" not in value and _HANDLE.fullmatch(value) is not None)


def _name(value):
    if (type(value) is str and len(value) <= 128 and "@" not in value
            and sum(c.isdecimal() for c in value) < 3
            and not any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") for c in value)):
        return value.strip()


def _words(value):
    folded = unicodedata.normalize("NFD", value.casefold())
    return re.findall(r"[^\W\d_]+", "".join(c for c in folded if not unicodedata.combining(c)))


def _valid_query(value):
    return _handle(value) or (type(value) is str and 2 <= len(value) <= 128
            and all(c.isalpha() or unicodedata.category(c).startswith("M") or c in " .-'’" for c in value)
            and any(len(word) >= 2 for word in _words(value)))


def _unique_object(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError
    return obj


def _run_names(resources, mode, request):
    proc = subprocess.run(
        [str(resources.parent / "MacOS" / "MessageBridge"), mode],
        input=json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode(),
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2.0, check=False,
        env={k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "TMPDIR", "LANG")
             if k in os.environ},
    )
    return proc


def contact_names(query: str, resources: Path, *, sending=False, thread_candidates=False) -> dict[str, str]:
    """Thread candidates require a separate exact check of the selected peer."""
    if (not isinstance(resources, Path) or not resources.is_absolute() or
            not _valid_query(query) or _handle(query)):
        raise ValueError
    try:
        if sending and thread_candidates:
            raise ValueError
        mode = "--thread-candidates" if thread_candidates else "--resolve-recipient" if sending else "--resolve-contact"
        proc = _run_names(resources, mode, {"handles": [], "match": query})
        if proc.returncode or len(proc.stdout) > 16384:
            raise ValueError
        page = json.loads(proc.stdout.decode("utf-8"), object_pairs_hook=_unique_object)
        if (type(page) is not dict or set(page) != {"matched", "names"} or
                type(page["names"]) is not dict or type(page["matched"]) is not list or
                len(page["matched"]) > 10 or len(page["names"]) != len(page["matched"]) or
                set(page["matched"]) != set(page["names"])):
            raise ValueError
        parts = _words(query)
        result, seen = {}, set()
        for handle, raw in page["names"].items():
            name = _name(raw)
            if (not _handle(handle) or not name or handle.lower() in seen or
                    not all(any(word.startswith(part) for word in _words(name)) for part in parts)):
                raise ValueError
            seen.add(handle.lower())
            result[handle if sending else handle.lower()] = name
        return result
    except Exception:
        # Never fall back to a partial result, another app, or a global read.
        raise ValueError from None


def _batch(handles, resources, match):
    request = {"handles": handles}
    if match is not None:
        request["match"] = match
    proc = _run_names(resources, "--resolve-batch", request)
    if len(proc.stdout) > 65536:
        return {}, set()
    value = json.loads(proc.stdout.decode("utf-8"), object_pairs_hook=_unique_object)
    if (proc.returncode or type(value) is not dict or set(value) != {"names", "matched"}
            or type(value["names"]) is not dict or len(value["names"]) > 40
            or type(value["matched"]) is not list or len(value["matched"]) > 20):
        return {}, set()

    matched = {h for h in value["matched"] if match and _handle(h)
               and (not _handle(match) or h.lower() == match.lower())}
    allowed = {h.lower(): h for h in matched}
    allowed.update((h.lower(), h) for h in handles)
    names = {}
    for handle, raw in value["names"].items():
        if not _handle(handle) or handle.lower() not in allowed:
            continue
        key = allowed[handle.lower()]
        name = _name(raw)
        # The requested handle and a matched card can differ in email casing.
        if key in names and names[key] != name:
            name = None
        names[key] = name
    return {k: v for k, v in names.items() if v}, matched


def resolve(handles: list[str], resources: Path, *, match: str | None = None) -> tuple[dict[str, str], set[str]]:
    """Look up the first 20 distinct exact addresses and an optional name filter."""
    if (type(handles) is not list or not isinstance(resources, Path) or not resources.is_absolute()
            or (match is not None and not _valid_query(match))):
        return {}, set()
    unique = {}
    for handle in handles:
        if _handle(handle):
            unique.setdefault(handle.lower(), handle)
            if len(unique) == 20:
                break
    if not unique and match is None:
        return {}, set()
    selected = list(unique.values())
    try:
        return _batch(selected, resources, match)
    except Exception:
        # Even an exception from a subprocess or malformed reply can contain PII.
        return {}, set()
