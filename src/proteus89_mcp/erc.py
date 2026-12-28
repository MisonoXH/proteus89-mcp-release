"""Fail-closed reader for the 8.09.02 Electrical Rules Check viewer report."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path, PureWindowsPath

_TITLE = "ELECTRICAL RULES CHECK"


def parse_erc(text: str, *, project=None, design_title=None) -> dict:
    """Parse one complete report. Parsing an archived file never asserts a live run."""
    result = dict(status="unverified", passed=False, messages=[])
    lines = [(i, s.strip()) for i, s in enumerate(text.splitlines(), 1) if s.strip()]

    def invalid(reason):
        return {**result, "reason": reason}

    if any(ord(c) < 32 and c not in "\r\n\t" for c in text):
        return invalid("binary report")
    if len(lines) < 13:
        return invalid("incomplete report")
    rows = [s for _, s in lines]
    if not rows[0].startswith("#I:ISIS Release 8.09.02 ") or rows.count(_TITLE) != 1:
        return invalid("unknown report format")
    compiling = re.fullmatch(r"#I:Compiling design '(.+\.pdsprj)'\.", rows[1], re.I)
    if not compiling or not re.fullmatch(r"%C=[\dA-F]{4},[\dA-F]{8}", rows[2]):
        return invalid("missing compiler header")
    path = PureWindowsPath(compiling[1])
    if project is not None and path != PureWindowsPath(project):
        return invalid("different compilation path")
    start = rows.index(_TITLE)
    if start < 3 or len(rows) < start + 10 or rows[start+1] != "=" * len(_TITLE):
        return invalid("truncated header")
    for i, field in enumerate(("Design", "Doc. no.", "Revision", "Author", "Created", "Modified"), start+2):
        if not rows[i].startswith(field + ":"):
            return invalid("missing design metadata")
    expected_design = design_title if project is not None and design_title else path.name
    if rows[start+2].split(":", 1)[1].strip() != expected_design:
        return invalid("different design name")
    if (rows[-2] not in ("Netlist generated OK.", "Netlist errors found.")
            or rows[-1] not in ("No ERC errors found.", "ERC errors found.")):
        return invalid("missing completion markers")
    result.update(project=str(path), netlist_ok=rows[-2] == "Netlist generated OK.",
                  erc_ok=rows[-1] == "No ERC errors found.")
    for line, s in lines[3:start] + lines[start+8:-2]:
        key, colon, message = s.partition(":")
        if not colon or not message.strip() or key not in ("#I", "#W", "#E", "WARNING", "ERROR", "UNDRIVEN"):
            return invalid(f"unknown diagnostic on line {line}")
        level = "info" if key == "#I" else "warning" if key in ("#W", "WARNING") else "error"
        pins = re.findall(r"(\S+),([^\s,]+) \([^)]+\)", message)
        result["messages"].append(dict(line=line, level=level, kind=key, text=message.strip(),
                                       pins=[f"{r}.{p}" for r, p in pins]))
    errors = sum(m["level"] == "error" for m in result["messages"])
    warnings = sum(m["level"] == "warning" for m in result["messages"])
    if bool(errors) != (not result["netlist_ok"] or not result["erc_ok"]):
        return invalid("diagnostics disagree with summary")
    return {**result, "status": "errors" if errors else "warnings" if warnings else "clean",
            "passed": not errors and not warnings, "error_lines": errors, "warning_lines": warnings}


def read_erc_file(path: Path, *, project=None, design_title=None) -> dict:
    data = Path(path).read_bytes()
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            result = parse_erc(data.decode(encoding), project=project, design_title=design_title)
            break
        except UnicodeDecodeError:
            continue
    else:
        encoding = None
        result = dict(status="unverified", passed=False, reason="undecodable report", messages=[])
    return dict(result, raw=str(path), sha256=hashlib.sha256(data).hexdigest(), encoding=encoding)
