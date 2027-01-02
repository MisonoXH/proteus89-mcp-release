"""Reconstruct five measured 8.9 controls from an explicit local library.

Only the host supplies paths. A snapshot lives for one template load, never
across a preview, a confirmation, the writer lock or the publication check.
"""

import re
import struct
from dataclasses import dataclass, replace
from pathlib import Path

from .device_definitions import decode_definition
from .device_index import _digest
from .device_library import selected_records
from .drawing.base import _pstr
from .drawing.gate_records import Device, Sheet
from .offline_controls import read_input, verify_local_control
from .offline_devices import INVERTER, LED, MCU, PROFILES, native_angle
from .offline_orientation import _positions
from .picker import Unverified, require

# Pin the complete files, including the index and unrelated entries. Never
# scan a directory for a substitute, even for names shared with DEVIEEE.
FILES = {
    "DEVICE.LIB": "a3be10331f33b1afe7f7e427df2fe98e4096365dc6201bbd73cef904fe821a3c",
    "DEVICE.IDX": "bbb7ea58269f6de0f8a2a9ecfbaccd67fa2fbb258666c07521b0e43b616abf31",
    "ACTIVE.LIB": "350f1a9c1a5e7b6a81f3f13817f84c4ec09765f32e6a969e1ed962377571e5bb",
    "ACTIVE.IDX": "08770861d94c89ecc72b602707cc013ea959c9e82b25fa0c6cfc806e51285551",
    "MCS8051.LIB": "fae307346e1cf675dc58c0c866ffa891a78030c0501263a574013dc5b4a91e3b",
    "MCS8051.IDX": "cb5a66b8b2d12cb7a7e8d5722f3469cd930264a6a438a58d8a61e8a5fbbfeadd",
}

# Fixed directory row and measured differences between each registered LIB
# record and the saved definition. No interpretation for other records.
_ROWS = {
    "CAP": ("DEVICE", 4, (52, 112, 172, 232)),
    "RES": ("DEVICE", 48, (52,)),
    LED: ("ACTIVE", 49, ()),
    INVERTER: ("ACTIVE", 63, ()),
    MCU: ("MCS8051", 36, (52,)),
}


@dataclass(frozen=True)
class LibraryFiles:
    blank_project: Path
    directory: Path

    def __post_init__(self):
        folder = self.directory.absolute()
        require(
            folder.resolve() == folder and folder.is_dir(),
            "expected local library directory",
        )
        path = self.blank_project.absolute()
        require(path.suffix.lower() == ".pdsprj", "expected a blank .pdsprj")
        object.__setattr__(self, "directory", folder)
        object.__setattr__(self, "blank_project", path)

    def blank(self):
        blob = read_input(self.blank_project, "blank project")
        verify_local_control("empty.pdsprj", blob)
        return blob


@dataclass(frozen=True)
class LibraryRecord:
    model: str
    library: str
    row: int
    lib_sha256: str
    idx_sha256: str
    definition_sha256: str


class LibrarySnapshot:
    """Read only requested LIB/IDX pairs, including RES for the LED pair."""

    def __init__(self, source: LibraryFiles):
        self.source = source
        self.files = {}
        self.failures = {}

    def _file(self, name):
        # A failure must affect all dependants of this file in this check.
        if name in self.failures:
            raise Unverified(self.failures[name])
        if name not in self.files:
            try:
                data = read_input(self.source.directory / name, name, limit=512 * 1024)
                require(
                    _digest(data) == FILES[name], f"unrecognized library file {name}"
                )
            except (OSError, ValueError) as exc:
                self.failures[name] = str(exc)
                raise
            self.files[name] = data
        return self.files[name]

    def device(self, model, embedded_sha256):
        stem, row, offsets = _ROWS[model]
        lib, idx = stem + ".LIB", stem + ".IDX"
        data, index = self._file(lib), self._file(idx)
        ((_, stamp, body),) = selected_records(data, index, {row: model})
        record = LibraryRecord(model, lib, row, FILES[lib], FILES[idx], _digest(body))
        definition = decode_definition(model, stamp, body)
        embedded = bytearray(body)
        for pos in offsets:
            require(
                body[pos : pos + 8] == bytes.fromhex("c2c2a400") * 2,
                f"unexpected {model} definition bytes",
            )
            embedded[pos : pos + 8] = bytes.fromhex("c8c8aa00") * 2
        require(_digest(embedded) == embedded_sha256, f"unverified {model} embedding")
        return _device(definition, bytes(embedded)), record


def _labels(model, props):
    """Encode the four measured default labels at the origin for Sheet.part."""
    spec = PROFILES[model]
    fields = _positions(model, spec.default_angle, (0, 0))
    texts = (
        spec.reference,
        spec.value,
        model,
        props.decode("ascii") if len(props) <= 50 else "",
    )
    raw = bytearray()
    for (kind, x, y, style), text, code in zip(
        fields, texts, (50, 53, 49, 48), strict=True
    ):
        visible = int(kind != "SUBCKT NAME")
        raw += b"\xff" + _pstr(text)
        raw += struct.pack(
            "<iiIHH", x, y, style << 16, 4 if kind == "PROPERTIES" else 0, code
        )
        raw += struct.pack(
            "<HIIIBBBB",
            0,
            381000 if kind == "COMPONENT ID" else 254000,
            203200,
            0,
            visible,
            32,
            255,
            visible,
        )
        raw += b"Default Font\0" + kind.encode("ascii") + bytes(5)
    return bytes(raw)


def _device(definition, embedded):
    model = definition.model
    spec = PROFILES[model]
    passive = model in ("RES", "CAP")
    defaults = dict(spec.properties)
    if passive:
        defaults["VALUE"] = spec.value
    require(
        definition.defaults == defaults
        and definition.device.get("PREFIX") == spec.reference[0]
        and definition.variants == (8 if model == LED else 0)
        and definition.text.count(b"{*COMPONENT}\n") == 1,
        f"unexpected {model} defaults",
    )
    # Keep native line breaks, omit the separate value label and pinout sections.
    component = definition.text.split(b"{*COMPONENT}\n", 1)[1]
    props = re.split(rb"(?m)^\{?\*", component, maxsplit=1)[0]
    pins = definition.pins
    if passive:
        props = props.removeprefix(f"{{VALUE={spec.value}}}\n".encode("ascii"))
        require(
            len(pins) == 2 and all(not p.number for p in pins),
            "unexpected passive pins",
        )
        pins = tuple(replace(p, number=p.name) for p in pins)
    angle = native_angle(model, spec.default_angle) * 10
    raw = bytes([8 if model == LED else 0]) + _labels(model, props)
    raw += struct.pack("<I", len(props)) + (props if len(props) > 50 else b"")
    raw += struct.pack("<H", len(pins)) + _pstr(model)
    raw += struct.pack("<iihHI", 0, 0, angle, 0, 1) + bytes(9 + 4 * len(pins))
    return Device(
        _pstr(model) + definition.stamp + embedded,
        raw,
        model,
        spec.package or "",
        props,
        pins,
        (0, 0),
        angle,
    )


def build_control(blank, devices, model, *, pair=False):
    """Build a candidate for the existing whole-archive and CDB checks."""
    spec = PROFILES[model]
    sheet = Sheet(blank, devices.copy())
    if model in ("RES", "CAP"):
        sheet.part(spec.reference, model, spec.value, 2, 4)
        if model == "CAP":
            # Measured only on the first CAP10 row of both registered controls.
            row = sheet.rows[0]
            require(len(row) == 43 and row[-4:] == bytes(4), "unexpected first CAP row")
            sheet.rows[0] = row[:-4] + b"\xff" * 4
        if pair:
            sheet.part(spec.reference[0] + "7", model, spec.value, 20, 10)
    elif model == LED:
        sheet.part("D1", LED, LED, 0, 0)
        sheet.part("R1", "RES", "10k", 12, 0)
    elif model == MCU:
        sheet.part(spec.reference, MCU, spec.value, -41, 18)
    else:
        require(model == INVERTER, "unknown library control")
        for i, x in enumerate((-18, 2, 22), 1):
            sheet.part(f"U{i}", INVERTER, INVERTER, x, 18)
    return sheet.build()
