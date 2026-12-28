"""Parser for logical SDF netlists exported by Proteus 8.9 SP2.

The 8.9 viewer writes a text export whose grammar is slightly different from
newer releases (for example the Save Text dialog appends ``.TXT`` and two-field
terminal rows are common).  This parser is deliberately limited to that
documented, observed format and rejects malformed counts instead of guessing.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class SdfFormatError(ValueError):
    """The text is not a well-formed SDF export."""


def _split_csv(line: str) -> list[str]:
    """Split one SDF record, honouring doubled quotes inside quoted fields."""
    fields: list[str] = []
    current: list[str] = []
    quoted = False
    index = 0
    while index < len(line):
        char = line[index]
        if char == '"':
            if quoted and index + 1 < len(line) and line[index + 1] == '"':
                current.append('"')
                index += 1
            else:
                quoted = not quoted
        elif char == "," and not quoted:
            fields.append("".join(current))
            current = []
        else:
            current.append(char)
        index += 1
    if quoted:
        raise SdfFormatError(f"Unterminated quoted CSV field: {line[:100]!r}")
    fields.append("".join(current))
    return fields


def _kv_fields(fields: list[str]) -> tuple[dict[str, str], list[str]]:
    properties: dict[str, str] = {}
    extras: list[str] = []
    for item in fields:
        item = item.strip()
        if not item:
            continue
        if "=" in item:
            key, value = item.split("=", 1)
            properties[key.strip()] = value.strip()
        else:
            extras.append(item)
    return properties, extras


def _count_from_marker(line: str) -> int:
    parts = _split_csv(line)
    if len(parts) < 2:
        raise SdfFormatError(f"Missing count in block marker: {line!r}")
    match = re.search(r"\d+", parts[1])
    if not match:
        raise SdfFormatError(f"Invalid block count: {line!r}")
    return int(match.group(0))


@dataclass(frozen=True)
class SdfEndpoint:
    reference: str
    section: str
    pin: str
    line: int

    @property
    def display(self) -> str:
        if self.section in ("", "PS"):
            return f"{self.reference}.{self.pin}"
        return f"{self.reference}.{self.section}.{self.pin}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "reference": self.reference,
            "section": self.section,
            "pin": self.pin,
            "id": self.display,
        }


@dataclass(frozen=True)
class SdfPart:
    reference: str
    device: str
    value: str
    properties: dict[str, str]
    extras: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"device": self.device, "value": self.value, "properties": dict(self.properties)}


@dataclass
class SdfNet:
    name: str
    pins: list[SdfEndpoint] = field(default_factory=list)
    terminals: list[dict[str, str]] = field(default_factory=list)
    properties: dict[str, str] = field(default_factory=dict)
    declared_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "declared_endpoint_rows": self.declared_count,
            "pins": [pin.to_dict() for pin in self.pins],
            "terminals": list(self.terminals),
            "properties": dict(self.properties),
        }


@dataclass
class SdfNetlist:
    header: str
    metadata: dict[str, str]
    properties: dict[str, str]
    modeldefs: list[str]
    parts: dict[str, SdfPart]
    nets: list[SdfNet]
    source_sha256: str | None = None
    encoding: str | None = None
    script_sha256: dict[str, str] = field(default_factory=dict)

    @property
    def counts(self) -> dict[str, int]:
        return {
            "parts": len(self.parts),
            "nets": len(self.nets),
            "pin_endpoints": sum(len(net.pins) for net in self.nets),
            "terminal_rows": sum(len(net.terminals) for net in self.nets),
        }

    def net_of(self, pin_id: str) -> SdfNet | None:
        wanted = pin_id.strip().lower()
        for net in self.nets:
            for pin in net.pins:
                if pin.display.lower() == wanted:
                    return net
        return None

    def to_dict(self, *, include_details: bool = True) -> dict[str, Any]:
        result: dict[str, Any] = {
            "header": self.header,
            "metadata": dict(self.metadata),
            "counts": self.counts,
            "source_sha256": self.source_sha256,
            "encoding": self.encoding,
        }
        if self.script_sha256:
            result["script_sha256"] = dict(self.script_sha256)
        if include_details:
            result.update(
                properties=dict(self.properties),
                modeldefs=list(self.modeldefs),
                parts={ref: part.to_dict() for ref, part in self.parts.items()},
                nets=[net.to_dict() for net in self.nets],
            )
        return result


def parse_sdf(text: str, *, source_sha256: str | None = None, encoding: str | None = None) -> SdfNetlist:
    """Parse an SDF 8.0 logical export into parts and nets.

    Counts in ``*PARTLIST`` and ``*NETLIST`` are checked.  Blank separator lines
    between blocks are tolerated; a torn or unsupported table raises
    :class:`SdfFormatError` with the one-based line number.
    """
    if not isinstance(text, str):
        raise TypeError("SDF text must be a string")
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    raw_lines = text.split("\n")
    lines: list[tuple[int, str]] = [(number, line) for number, line in enumerate(raw_lines, 1)]
    cursor = 0

    def error(message: str, line_number: int | None = None) -> SdfFormatError:
        if line_number is not None:
            return SdfFormatError(f"line {line_number}: {message}")
        return SdfFormatError(message)

    def peek_nonblank() -> tuple[int, str]:
        nonlocal cursor
        while cursor < len(lines) and not lines[cursor][1].strip():
            cursor += 1
        if cursor >= len(lines):
            raise error("Unexpected end of SDF document")
        return lines[cursor]

    def take_nonblank() -> tuple[int, str]:
        nonlocal cursor
        item = peek_nonblank()
        cursor += 1
        return item

    def take_raw(count: int, what: str) -> list[tuple[int, str]]:
        nonlocal cursor
        if cursor + count > len(lines):
            raise error(f"{what} declares {count} rows but the document ends early")
        taken = lines[cursor : cursor + count]
        cursor += count
        return taken

    first_number, header = peek_nonblank()
    if not header.startswith("ISIS SCHEMATIC DESCRIPTION FORMAT"):
        raise error("Not an ISIS SDF netlist (missing expected header)", first_number)
    take_nonblank()
    metadata: dict[str, str] = {}
    while cursor < len(lines):
        line_number, line = lines[cursor]
        stripped = line.strip()
        if stripped.startswith("*PROPERTIES,"):
            break
        cursor += 1
        if not stripped:
            continue
        if ":" in stripped:
            key, value = stripped.split(":", 1)
            metadata[key.strip().lower().replace(" ", "_").replace(".", "")] = value.strip()

    if cursor >= len(lines):
        raise error("Missing *PROPERTIES block")
    _, marker = take_nonblank()
    if not marker.startswith("*PROPERTIES,"):
        raise error("Expected *PROPERTIES block", lines[cursor - 1][0])
    property_rows = take_raw(_count_from_marker(marker), "*PROPERTIES")
    properties: dict[str, str] = {}
    for line_number, row in property_rows:
        if not row.strip():
            continue
        parsed, extras = _kv_fields(_split_csv(row))
        properties.update(parsed)
        if extras:
            raise error(f"Unrecognised property entries {extras!r}", line_number)

    line_number, marker = take_nonblank()
    if not marker.startswith("*MODELDEFS,"):
        raise error("Expected *MODELDEFS block", line_number)
    modeldefs = [row.strip() for _, row in take_raw(_count_from_marker(marker), "*MODELDEFS") if row.strip()]

    line_number, marker = take_nonblank()
    scripts = {}
    while marker.startswith("*SCRIPT PROGRAM "):
        name = marker.removeprefix("*SCRIPT PROGRAM ").strip()
        if not re.fullmatch(r"[\w.-]+", name, re.ASCII) or name in scripts:
            raise error("Invalid or duplicate program", line_number)
        body = []
        while cursor < len(lines):
            n, row = take_raw(1, "SCRIPT")[0]
            if row.strip() == "*ENDSCRIPT":
                break
            if row.strip().startswith("*"):
                raise error("Unexpected block inside SCRIPT", n)
            body.append(row)
        else:
            raise error("Missing *ENDSCRIPT", line_number)
        if not any(row.strip() for row in body):
            raise error("Empty SCRIPT", line_number)
        scripts[name] = hashlib.sha256("\n".join(body).encode()).hexdigest()
        line_number, marker = take_nonblank()
    if not marker.startswith("*PARTLIST,"):
        raise error("Expected *PARTLIST block", line_number)
    part_count = _count_from_marker(marker)
    parts: dict[str, SdfPart] = {}
    for _ in range(part_count):
        row_line, row = take_nonblank()
        fields = _split_csv(row.strip())
        if len(fields) < 3:
            raise error(f"Malformed part row (need ref, device, value): {row!r}", row_line)
        reference, device, value = (part.strip() for part in fields[:3])
        if not reference:
            raise error("Empty part reference", row_line)
        if reference in parts:
            raise error(f"Duplicate part reference {reference!r}", row_line)
        props, extras = _kv_fields(fields[3:])
        parts[reference] = SdfPart(reference, device, value, props, tuple(extras))

    line_number, marker = take_nonblank()
    if not marker.startswith("*NETLIST,"):
        raise error("Expected *NETLIST block", line_number)
    net_count = _count_from_marker(marker)
    nets: list[SdfNet] = []
    for _ in range(net_count):
        header_line, raw_header = take_nonblank()
        header_fields = _split_csv(raw_header.strip())
        if len(header_fields) < 2:
            raise error(f"Malformed net header: {raw_header!r}", header_line)
        name = header_fields[0].strip()
        count_text = header_fields[1].strip()
        try:
            endpoint_rows = int(count_text)
        except ValueError as exc:
            raise error(f"Invalid net endpoint count {count_text!r}", header_line) from exc
        if endpoint_rows < 0:
            raise error(f"Negative endpoint count on net {name!r}", header_line)
        net_props, extras = _kv_fields(header_fields[2:])
        if extras:
            raise error(f"Unrecognised net property entries {extras!r}", header_line)
        net = SdfNet(name=name, properties=net_props, declared_count=endpoint_rows)
        for _row in range(endpoint_rows):
            endpoint_line, raw_endpoint = take_nonblank()
            endpoint_fields = [field.strip() for field in _split_csv(raw_endpoint.strip())]
            if len(endpoint_fields) == 2 and endpoint_fields[0] and endpoint_fields[1]:
                net.terminals.append({"name": endpoint_fields[0], "kind": endpoint_fields[1]})
            elif len(endpoint_fields) == 3 and all(endpoint_fields):
                net.pins.append(SdfEndpoint(endpoint_fields[0], endpoint_fields[1], endpoint_fields[2], endpoint_line))
            else:
                raise error(f"Unsupported net endpoint row {raw_endpoint!r}", endpoint_line)
        nets.append(net)

    # Stop at the first non-blank trailing line.  The 8.9 text export normally
    # ends after a few blank lines; anything else may be a truncated append.
    if cursor < len(lines) and any(line.strip() for _, line in lines[cursor:]):
        next_line, next_text = next((number, line) for number, line in lines[cursor:] if line.strip())
        raise error(f"Unexpected trailing content: {next_text[:100]!r}", next_line)
    return SdfNetlist(
        header=header.strip(),
        metadata=metadata,
        properties=properties,
        modeldefs=modeldefs,
        script_sha256=scripts,
        parts=parts,
        nets=nets,
        source_sha256=source_sha256,
        encoding=encoding,
    )


def read_sdf_file(path: str | Path) -> SdfNetlist:
    """Read and parse a text export saved by the 8.9 NETLIST viewer."""
    file_path = Path(path)
    data = file_path.read_bytes()
    if not data:
        raise SdfFormatError(f"Empty SDF file: {file_path}")
    digest = hashlib.sha256(data).hexdigest()
    last_error: UnicodeDecodeError | None = None
    for encoding in ("utf-8-sig", "gb18030", "cp1252"):
        try:
            text = data.decode(encoding)
            result = parse_sdf(text, source_sha256=digest, encoding=encoding)
            return result
        except UnicodeDecodeError as exc:
            last_error = exc
            continue
    raise SdfFormatError(f"Could not decode SDF text in {file_path}: {last_error}")

