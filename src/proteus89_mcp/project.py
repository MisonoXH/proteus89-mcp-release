"""Read-only inspection of the Proteus ZIP-based .pdsprj container."""

from __future__ import annotations

import hashlib
import struct
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET


class ProjectFormatError(ValueError):
    pass


def sha256_file(path: str | Path, *, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while chunk := stream.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def _epoch_text(value: str | None) -> str | None:
    if not value:
        return None
    try:
        from datetime import datetime, timezone

        return datetime.fromtimestamp(int(value), tz=timezone.utc).isoformat()
    except (ValueError, OSError, OverflowError):
        return None


def inspect_project(path: str | Path, *, verify_archive: bool = True) -> dict[str, Any]:
    """Return container metadata without extracting or modifying the project.

    Proteus 8.9 SP2 saves projects it opened with FILEVER="821" and RELEASE="809".
    That is a file-format number, not the marketing product version.
    """
    file_path = Path(path).resolve()
    if file_path.suffix.lower() != ".pdsprj":
        raise ProjectFormatError("Expected a .pdsprj file")
    if not file_path.is_file():
        raise ProjectFormatError(f"Project does not exist: {file_path}")
    stat = file_path.stat()
    result: dict[str, Any] = {
        "path": str(file_path),
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "sha256": sha256_file(file_path),
    }
    try:
        with zipfile.ZipFile(file_path) as archive:
            names = archive.namelist()
            if len(set(names)) != len(names):
                raise ProjectFormatError("Project archive contains duplicate member names")
            infos = archive.infolist()
            if sum(info.file_size for info in infos) > 256 * 1024 * 1024:
                raise ProjectFormatError("Project expands beyond the 256 MiB inspection limit")
            result["members"] = [
                {"name": info.filename, "size": info.file_size, "compressed": info.compress_size}
                for info in infos
            ]
            if verify_archive:
                damaged = archive.testzip()
                if damaged is not None:
                    raise ProjectFormatError(f"ZIP CRC mismatch in member {damaged!r}")
            required = {"PROJECT.XML", "ROOT.DSN", "ROOT.CDB"}
            missing = sorted(required - set(names))
            if missing:
                raise ProjectFormatError(f"Not a Proteus project; missing members: {missing}")
            try:
                root = ET.fromstring(archive.read("PROJECT.XML"))
            except ET.ParseError as exc:
                raise ProjectFormatError(f"PROJECT.XML is not well-formed: {exc}") from exc
            if root.tag.upper() != "PROJECT":
                raise ProjectFormatError(f"Unexpected PROJECT.XML root element: {root.tag!r}")
            result["title"] = root.get("TITLE")
            timestamp = next((child for child in root if child.tag.upper() == "TIMESTAMP"), None)
            if timestamp is not None:
                attrs = {key.upper(): value for key, value in timestamp.attrib.items()}
                result["file_format"] = attrs.get("FILEVER")
                result["release"] = attrs.get("RELEASE")
                result["created"] = _epoch_text(attrs.get("CREATED"))
                result["modified"] = _epoch_text(attrs.get("MODIFIED"))
                result["created_raw"] = attrs.get("CREATED")
                result["modified_raw"] = attrs.get("MODIFIED")
            dsn = archive.read("ROOT.DSN")
            cdb = archive.read("ROOT.CDB")
            result["dsn_size"] = len(dsn)
            result["cdb_size"] = len(cdb)
            if not dsn.startswith(b"ISIS SCHEMATIC FILE\x1a"):
                raise ProjectFormatError("ROOT.DSN does not have the ISIS schematic signature")
            result["cdb_header_version"] = struct.unpack_from("<I", cdb, 0)[0] if len(cdb) >= 4 else None
            result["is_89sp2_format"] = (
                result.get("file_format") == "821" and result.get("release") == "809"
            )
    except zipfile.BadZipFile as exc:
        raise ProjectFormatError(f"Not a ZIP-based .pdsprj project: {exc}") from exc
    return result


def describe_format(info: dict[str, Any]) -> str:
    """Short, human-readable description used in tool results."""
    if info.get("is_89sp2_format"):
        return "Proteus 8.9 SP2 save format (FILEVER 821, RELEASE 809)"
    fmt, release = info.get("file_format"), info.get("release")
    return f"Proteus project format FILEVER={fmt}, RELEASE={release}"

