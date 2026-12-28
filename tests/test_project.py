from __future__ import annotations

import struct
import zipfile
from pathlib import Path

import pytest

from proteus89_mcp.project import (
    ProjectFormatError,
    describe_format,
    inspect_project,
    sha256_file,
)


def _make_project(path: Path, *, filever: str = "821", release: str = "809") -> None:
    project_xml = (
        "<?xml version='1.0' encoding='UTF-8' standalone='yes'?>\n"
        f'<PROJECT TITLE="Test &amp; Demo"><TIMESTAMP RELEASE="{release}" MODIFIED="1797526000" '
        f'FILEVER="{filever}" CUSTID="1" CREATED="1700000000"/><SCRIPTS/></PROJECT>'
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("PROJECT.XML", project_xml.encode("utf-8"))
        archive.writestr("ROOT.DSN", b"ISIS SCHEMATIC FILE\x1a\x00demo")
        archive.writestr("ROOT.CDB", struct.pack("<I", 5) + b"\x00" * 16)


def test_inspect_project_recognises_89sp2_save(tmp_path: Path) -> None:
    path = tmp_path / "demo.pdsprj"
    _make_project(path)
    info = inspect_project(path)
    assert info["title"] == "Test & Demo"
    assert info["file_format"] == "821"
    assert info["release"] == "809"
    assert info["cdb_header_version"] == 5
    assert info["is_89sp2_format"] is True
    assert info["sha256"] == sha256_file(path)
    assert info["size"] == path.stat().st_size
    assert info["members"][0]["name"] == "PROJECT.XML"
    assert describe_format(info).startswith("Proteus 8.9 SP2 save format")


def test_inspect_project_does_not_claim_other_format(tmp_path: Path) -> None:
    path = tmp_path / "other.pdsprj"
    _make_project(path, filever="847", release="816")
    info = inspect_project(path)
    assert info["is_89sp2_format"] is False
    assert "FILEVER=847" in describe_format(info)


def test_inspect_project_rejects_non_zip(tmp_path: Path) -> None:
    path = tmp_path / "broken.pdsprj"
    path.write_bytes(b"not a zip")
    with pytest.raises(ProjectFormatError, match="ZIP-based"):
        inspect_project(path)


def test_inspect_project_rejects_missing_members(tmp_path: Path) -> None:
    path = tmp_path / "empty-zip.pdsprj"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("hello.txt", "hi")
    with pytest.raises(ProjectFormatError, match="missing members"):
        inspect_project(path)


def test_inspect_project_requires_pdsprj_suffix(tmp_path: Path) -> None:
    path = tmp_path / "something.zip"
    _make_project(path)
    with pytest.raises(ProjectFormatError, match="Expected a .pdsprj"):
        inspect_project(path)


def test_inspect_project_rejects_bad_dsn_signature(tmp_path: Path) -> None:
    path = tmp_path / "bad-dsn.pdsprj"
    _make_project(path)
    with zipfile.ZipFile(path) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    members["ROOT.DSN"] = b"not a schematic"
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    with pytest.raises(ProjectFormatError, match="ISIS schematic signature"):
        inspect_project(path)

