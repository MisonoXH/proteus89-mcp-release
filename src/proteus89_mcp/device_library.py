"""Read-only directory reader for observed 8.9 device library layouts.

Never scan arbitrary binary payloads for names. A directory row must reference
a bounded record with its own length-prefixed device text. IDX has no model
names: cross-check the count and the corresponding four bytes of each row.
"""

from __future__ import annotations

import itertools
import re
import struct

DEVICE = b"DEVICE LIBRARY\x1a\0"
INDEX = b"DEVICE LIBRARY INDEX\x1a".ljust(32, b"\0")
STARTS = {400: 32, 0x100190: 160}
ROW = struct.Struct("<64sI4s8x")
PACKAGE = re.compile(rb"[a-zA-Z0-9_./+-]{1,80}")


class LibraryError(ValueError):
    """The file cannot be used as a source of device identities."""


def _check(condition, message):
    if not condition:
        raise LibraryError(message)


def _u32(data, pos):
    _check(0 <= pos <= len(data) - 4, "truncated integer")
    return struct.unpack_from("<I", data, pos)[0]


def _check_index(data, stamps, *, header=INDEX):
    _check(data.startswith(header) and _u32(data, 32) == 102, "unsupported IDX")
    _check(_u32(data, 36) == len(stamps), "IDX count mismatch")
    pos = 40
    for stamp in stamps:
        _check(data[pos : pos + 4] == stamp, "IDX row mismatch")
        pos += 4
        for _ in range(6):
            end = data.find(b"\0", pos)
            _check(end >= 0, "truncated IDX field")
            pos = end + 1
        pos += 4
    _check(data[pos:] == b"\x78\x56\x34\x12", "invalid IDX trailer")


def _packages(text):
    """Only literal defaults and complete, counted package declarations."""
    section = None
    defaults, choices = set(), set()
    for line in text.splitlines():
        if line.startswith((b"{*", b"*")):
            section = line
        if not line.startswith(b"{PACKAGE=") or not line.endswith(b"}"):
            continue
        token = line[9:-1]
        if section == b"{*COMPONENT}" and PACKAGE.fullmatch(token):
            defaults.add(token.decode("ascii"))
        elif section == b"{*PROPDEFS}":
            _, sep, tail = token.partition(b",PACKAGE,")
            if sep:
                count, *values = tail.split(b",")
                if count == str(len(values)).encode() and all(
                    PACKAGE.fullmatch(v) for v in values
                ):
                    choices.update(v.decode("ascii") for v in values)
    default = next(iter(defaults)) if len(defaults) == 1 else None
    if default:
        choices.add(default)
    return default, sorted(choices)


def _directory(data, idx):
    _check(data.startswith(DEVICE) and len(data) >= 32, "invalid LIB header")
    layout, capacity, count, flags, reserved = struct.unpack_from("<IIHHI", data, 16)
    start = STARTS.get(layout)
    _check(
        start is not None and flags in (0, 1, 2) and not reserved,
        "unsupported LIB layout",
    )
    table_end = start + capacity * ROW.size
    _check(count <= capacity and table_end <= len(data), "invalid LIB directory")
    rows = list(ROW.iter_unpack(data[start : start + count * ROW.size]))
    if idx is not None:
        _check_index(idx, [stamp for _, _, stamp in rows])

    # Reject overlapping spans before slicing any potentially repeated large payload.
    spans = []
    for _, pos, _ in rows:
        size = _u32(data, pos)
        end = pos + size
        _check(
            pos >= table_end and size >= 12 and end <= len(data),
            "invalid LIB record bounds",
        )
        spans.append((pos, end))
    ordered = sorted(spans)
    _check(
        all(a[1] <= b[0] for a, b in itertools.pairwise(ordered)),
        "overlapping LIB records",
    )
    return rows, spans


def selected_records(data, idx, requested):
    """Read only the requested directory rows from a digest-checked snapshot."""
    rows, spans = _directory(data, idx)
    for number, expected in requested.items():
        _check(0 <= number < len(rows), "invalid candidate row")
        field, pos, stamp = rows[number]
        _check(
            field.rstrip(b"\0") == expected.encode("latin1"), "candidate name mismatch"
        )
        yield number, stamp, data[pos : spans[number][1]]


def parse_library(data: bytes, idx: bytes | None) -> dict:
    """Return only catalog metadata. Never return record bodies or geometry."""
    if data.startswith((b"SYMBOL LIBRARY\x1a", b"PACKAGE LIBRARY\x1a")):
        return {"kind": "non_device", "devices": []}
    rows, spans = _directory(data, idx)
    devices = []
    pinouts = instruments = 0
    for number, (field, pos, _) in enumerate(rows):
        end = spans[number][1]
        name, sep, padding = field.partition(b"\0")
        _check(sep and name.strip() and not any(padding), "invalid LIB name")
        _check(all(32 <= b <= 126 or b == 176 for b in name), "unknown LIB encoding")
        if (
            name.startswith(b"[")
            and name.endswith(b"]")
            and data.startswith(b"*PINOUT ", pos + 4, end)
        ):
            pinouts += 1
            continue
        offset = pos + _u32(data, pos + 4)
        _check(
            pos + 8 <= offset <= end - 4 and _u32(data, offset) == end - offset - 4,
            "invalid device text length",
        )
        text = data[offset + 4 : end]
        _check(
            text.startswith((b"{*DEVICE}\n", b"{*DEVICE}\r\n"))
            and text.endswith(b"\0")
            and b"\0" not in text[:-1],
            "invalid device text",
        )
        if name.startswith(b"$"):
            instruments += 1
            continue
        default, packages = _packages(text[:-1])
        devices.append([number, name.decode("latin1"), default, packages])

    return {
        "kind": "device",
        "devices": devices,
        "pinouts": pinouts,
        "instruments": instruments,
        "index": "checked" if idx is not None else "missing",
    }
