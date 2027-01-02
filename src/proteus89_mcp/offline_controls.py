"""Verify user-supplied 8.9 controls without shipping or rewriting a project."""

import re
import struct
import zlib
from datetime import datetime, timedelta, timezone
from io import BytesIO
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from .device_index import _digest, _encode
from .picker import Unverified, require
from .placement import native_save_times

_MEMBERS = ("PROJECT.XML", "ROOT.CDB", "ROOT.DSN", "SCRIPTS/PWRRAILS.DAT")

# SHA-256 of the sorted member name -> payload SHA-256 mapping. The alternate
# MCU and NOT fingerprints are full offline reconstructions without the unused
# RES and generator definitions, respectively. No definition is skipped here.
CONTENT = {
    "at89c51.pdsprj": (
        "cf49b6c1872bc3eb8cf00e23b6f1caaaabb88edcfd86a340e9e8aedfc4d99a2c",
        "d78010bf15a625ce641ebf3186d0b04f68f100baab4743f7c33f650366b40e3c",
    ),
    "cap-pair.pdsprj": (
        "a9ab93a3b9163ea21dfb715ba8a688b36144169ef30fd13588a6d0e9a2d11469",
    ),
    "cap-single.pdsprj": (
        "ef0c65b1a6091d9986bd620065da4fdc94068dd8ecb45a44f00c91737de87f9c",
    ),
    "empty.pdsprj": (
        "a5f12f84ec1342d33799765de5e83142d3cd04c81369ffc1fb2aa28f7988913b",
    ),
    "led-res.pdsprj": (
        "f81aa5ba3194a17b25bc477843b15cdb3797c9cc8ba0a108e05b45ef205b2f7c",
    ),
    "not.pdsprj": (
        "5c9a94c4b7da838c853f15396ea04f527b22c4ebf63c42ea4653be984772ee65",
        "e33a1dfa27856a71dbafe82ae73720f4b6e2d0049a4dc0d75c0ed39e09e7ee86",
    ),
    "res-pair.pdsprj": (
        "7f855144fef06ec82f6dccd62cde325619051334c872e7d5e088759ed64f094b",
    ),
    "res-single.pdsprj": (
        "090cf9788f097bf387fd3dca52fa1685e132449306b89b73fd5677baf01e4901",
    ),
}


def read_input(path, name, *, limit=65536):
    """Read one fixed local input. Check the bound again on the open stream."""
    require(
        path.resolve() == path and not path.is_symlink() and path.is_file(),
        f"missing or redirected {name}",
    )
    require(path.stat().st_size <= limit, f"oversized {name}")
    with path.open("rb") as stream:
        blob = stream.read(limit + 1)
    require(len(blob) <= limit, f"oversized {name}")
    return blob


def _read_members(blob):
    """Bound decompression before any schematic or symbol parser sees the input."""
    with ZipFile(BytesIO(blob)) as archive:
        require(
            not archive.comment
            and tuple(archive.namelist()) == _MEMBERS
            and blob[-22:-18] == b"PK\x05\x06",
            "unexpected control archive members",
        )
        offset = 0
        for info in archive.infolist():
            require(
                info.header_offset == offset
                and info.orig_filename == info.filename
                and not info.extra
                and not info.comment
                and info.compress_type == ZIP_DEFLATED
                and info.flag_bits in (0, 2)
                and 0 < info.file_size <= 73728,
                "unexpected control archive layout",
            )
            offset += 30 + len(info.filename) + info.compress_size
        require(offset == archive.start_dir, "unexpected control archive offsets")
        return {name: archive.read(name) for name in _MEMBERS}


def verify_local_control(filename, blob, *, blank=None):
    """Check a known layout. Only local provenance varies, never the circuit.

    The original bytes are used for reconstruction and plan fingerprints.
    same_native_save additionally requires each control to match the blank's
    creation record and full XML (including customer identity) except save time.
    """
    try:
        members = _read_members(blob)
    except (BadZipFile, EOFError, NotImplementedError, zlib.error) as exc:
        raise Unverified(f"invalid control archive {filename}") from exc
    dsn = members["ROOT.DSN"]
    xml = members["PROJECT.XML"]
    members["ROOT.DSN"] = dsn[:111] + dsn[119:139] + dsn[147:173] + dsn[181:]
    normalized, count = re.subn(
        rb'(MODIFIED|CREATED|CUSTID)="[0-9]{1,10}"', rb'\1=""', xml
    )
    members["PROJECT.XML"] = normalized
    digest = _digest(_encode({name: _digest(data) for name, data in members.items()}))
    require(
        count == 3 and digest in CONTENT[filename],
        f"unrecognized control content {filename}",
    )
    # Both independent wizard outputs have an earlier XML modification
    # time than the DSN. Never carry the inconsistency into generated files.
    require(len(dsn) >= 181, "truncated control")
    created, modified = struct.unpack_from("<II", dsn, 173)
    date = datetime.fromtimestamp(created, timezone(timedelta(hours=8)))
    require(
        dsn[111:119] == date.strftime("%y/%m/%d").encode("ascii"),
        "DSN creation date disagrees with CREATED",
    )
    if (
        filename == "empty.pdsprj"
        and modified == created + 1
        and f'CREATED="{created}"'.encode("ascii") in xml
        and f'MODIFIED="{created}"'.encode("ascii") in xml
    ):
        raise Unverified(
            "wizard blank has inconsistent timestamps: save a separate empty copy "
            "in Proteus 8.9 SP2 and use that saved file as empty.pdsprj"
        )
    native_save_times(dsn, xml)
    if blank is not None:
        # Give a useful diagnostic before the full template reconstruction.
        # Neither field is displayed, changed in the source or copied between files.
        with ZipFile(BytesIO(blank)) as archive:
            origin = archive.read("PROJECT.XML")
        require(
            re.sub(rb'MODIFIED="[0-9]+"', b"", origin)
            == re.sub(rb'MODIFIED="[0-9]+"', b"", xml),
            f"{filename} requires the same blank (creation and project identity)",
        )
    return digest
