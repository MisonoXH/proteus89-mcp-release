"""Synthetic, local-only library fixtures. No vendor files or running PDS required."""

import os
import struct
from dataclasses import replace

import pytest

from proteus89_mcp import device_index as di
from proteus89_mcp.config import ConfigurationError, Settings
from proteus89_mcp.device_library import LibraryError, parse_library
from proteus89_mcp.writer import WriterBusy, writer

BUILD = "8.9.28501.0"


def fixture(*names, package="PK1", extended=False):
    start = 160 if extended else 32
    layout = 0x100190 if extended else 400
    header = b"DEVICE LIBRARY\x1a\0" + struct.pack(
        "<IIHHI", layout, len(names), len(names), 1, 0
    )
    directory = bytearray(header.ljust(start, b"\0"))
    payload = bytearray()
    idx = bytearray(
        b"DEVICE LIBRARY INDEX\x1a".ljust(32, b"\0")
        + struct.pack("<II", 102, len(names))
    )
    for i, name in enumerate(names):
        stamp = 100 + i
        offset = start + 80 * len(names) + len(payload)
        directory.extend(struct.pack("<64sII8x", name.encode(), offset, stamp))
        idx.extend(struct.pack("<I", stamp) + b"Test\0\0\0\0\0description\0" + bytes(4))
        if name.startswith("["):
            body = b"*PINOUT Test\n\0"
        else:
            text = (
                "{*DEVICE}\n{*PROPDEFS}\n{PACKAGE=Type,PACKAGE,2," + package + ",ALT}\n"
                "{*COMPONENT}\n{PACKAGE=" + package + "}\n{*INDEX}\n{PACKAGE=FAKE}\n\0"
            ).encode()
            body = struct.pack("<II", 8, len(text)) + text
        payload.extend(struct.pack("<I", len(body) + 4) + body)
    return bytes(directory + payload), bytes(idx) + b"\x78\x56\x34\x12"


@pytest.fixture
def cfg(tmp_path):
    root = tmp_path / "库"
    root.mkdir()
    data, idx = fixture("A-1", "B")
    (root / "Test.LIB").write_bytes(data)
    (root / "Test.IDX").write_bytes(idx)
    return Settings(tmp_path, (tmp_path,), tmp_path / ".proteus-mcp")


def scan(cfg, **kwargs):
    return di.open_catalog(cfg, ["库"], build=BUILD, **kwargs)


def test_lookup_ambiguity_packages_and_aliases(cfg):
    root = cfg.workspace / "库"
    (root / "Other.lib").write_bytes(
        fixture("A-1", "A1", "$METER", "[MAP]", package="PK2", extended=True)[0]
    )
    (root / "OtherSymbols.LIB").write_bytes(b"SYMBOL LIBRARY\x1a")
    cat = scan(cfg)
    summary = cat.summary()
    assert not cat.errors and summary["candidates"] == 4
    assert summary["distinct_models"] == 3 and summary["ambiguous_models"] == 1
    assert (
        summary["pinouts"]
        == summary["instruments"]
        == summary["non_device_libraries"]
        == 1
    )
    assert summary["without_idx"] == [str(root / "Other.lib")]
    found = cat.search(" a-1 ")
    assert (
        found["state"] == "ambiguous"
        and len({m["candidate_id"] for m in found["matches"]}) == 2
    )
    assert cat.search("A1")["state"] == "single"
    assert cat.search("A")["state"] == "not_found"
    assert cat.search("A-1", package="FAKE")["matches"] == []
    assert cat.search("A-1", package="ALT")["state"] == "ambiguous"
    assert cat.search("A-1", library="test.lib", package="PK2")["state"] == "not_found"
    hit = cat.search("A-1", package="pk2")["matches"][0]
    assert hit["index"] == "missing" and hit["unit"] is None
    assert hit["capabilities"] == ["search"]
    assert cat.search("b", aliases=[("B", "a1")])["state"] == "ambiguous"
    assert (
        cat.search("alt-name", aliases=[("ALT-NAME", "B")])["matches"][0]["matched_by"]
        == "alias"
    )
    assert not cat.search("alt-name")["matches"]
    with pytest.raises(ValueError, match="Empty"):
        cat.search(" ")


@pytest.mark.parametrize(
    "offset,value",
    [
        (0, 0),
        (16, 0),
        (24, 8),
        (96, 1),
        (176, 192),
        (192, 0),
        (196, 0),
        (200, 0),
        (204, 1),
    ],
)
def test_bad_lib_rejected(offset, value):
    data, _ = fixture("A", "B")
    bad = bytearray(data)
    struct.pack_into("<I", bad, offset, value)
    with pytest.raises(LibraryError):
        parse_library(bytes(bad), None)


@pytest.mark.parametrize("offset", [0, 32, 36, 40, -1])
def test_bad_idx_rejected(offset):
    data, idx = fixture("A")
    bad = bytearray(idx)
    bad[offset] ^= 1
    with pytest.raises(LibraryError, match="IDX"):
        parse_library(data, bytes(bad))


def test_read_only_and_cache_hit(cfg, monkeypatch):
    ro = replace(cfg, read_only=True)
    first = scan(ro)
    assert first.cache == "missing" and not cfg.artifact_dir.exists()
    with pytest.raises(ConfigurationError, match="read-only"):
        scan(ro, refresh=True)
    assert not cfg.artifact_dir.exists()
    created = scan(cfg, refresh=True)
    assert created.stored and created.search("B") == first.search("B")
    monkeypatch.setattr(
        di, "parse_library", lambda *_: pytest.fail("unexpected reparse")
    )
    hit = scan(ro)
    assert hit.cache == "hit" and hit.search("B") == first.search("B")
    assert scan(cfg, refresh=True).stored is False


def test_digest_changes_even_if_timestamp_and_size_match(cfg):
    old = scan(cfg, refresh=True)
    source = cfg.workspace / "库/Test.LIB"
    st = source.stat()
    source.write_bytes(fixture("C-3", "B")[0])
    os.utime(source, ns=(st.st_atime_ns, st.st_mtime_ns))
    latest = scan(cfg)
    assert latest.cache == "stale" and not latest.stored
    assert latest.search("A-1")["state"] == "not_found"
    assert latest.search("C-3")["state"] == "single"
    assert latest.search("B") != old.search("B")
    assert scan(cfg, refresh=True).stored
    assert scan(cfg).cache == "hit"


def test_build_format_and_root_set_invalidate(cfg, monkeypatch):
    old = scan(cfg, refresh=True)
    other = di.open_catalog(cfg, ["库"], build="new")
    assert other.cache == "stale" and old.search("B") != other.search("B")
    extra = cfg.workspace / "extra"
    extra.mkdir()
    assert di.open_catalog(cfg, [extra, "库"], build=BUILD).cache == "stale"
    monkeypatch.setattr(di, "FORMAT", 999)
    assert scan(cfg).cache == "stale"


def test_missing_or_damaged_evidence_never_reuses_old_rows(cfg):
    before = scan(cfg, refresh=True)
    path = di._cache_path(cfg)
    original = path.read_bytes()
    idx = cfg.workspace / "库/Test.IDX"
    idx.write_bytes(b"bad")
    damaged = scan(cfg, refresh=True)
    assert damaged.errors and not damaged.stored
    assert damaged.search("B")["partial"] and not damaged.search("B")["matches"]
    assert path.read_bytes() == original
    idx.unlink()
    without = scan(cfg)
    assert without.cache == "stale" and without.search("B") != before.search("B")
    idx.write_bytes(fixture("A-1", "B")[1])
    (cfg.workspace / "库/Test.LIB").unlink()
    missing = scan(cfg, refresh=True)
    assert missing.errors and not missing.search("B")["matches"]
    assert path.read_bytes() == original


def test_wrong_root_missing_directory_and_corrupt_cache(cfg):
    with pytest.raises(ConfigurationError, match="outside"):
        di.open_catalog(cfg, [".."], build=BUILD)
    missing = di.open_catalog(cfg, ["unknown"], build=BUILD, refresh=True)
    assert missing.errors and not missing.stored
    scan(cfg, refresh=True)
    path = di._cache_path(cfg)
    path.write_bytes(b"interrupted")
    result = scan(cfg)
    assert result.cache == "corrupt" and result.search("B")["state"] == "single"
    assert path.read_bytes() == b"interrupted"
    assert scan(cfg, refresh=True).stored


def test_writer_contention_and_interrupted_publish(cfg, monkeypatch):
    scan(cfg, refresh=True)
    path = di._cache_path(cfg)
    before = path.read_bytes()
    with writer(independent=True):
        assert scan(cfg).cache == "hit"
        with pytest.raises(WriterBusy):
            scan(cfg, refresh=True)
    (cfg.workspace / "库/extra.lib").write_bytes(fixture("X")[0])

    def fail(*args):
        raise PermissionError("interrupted")

    monkeypatch.setattr(di.os, "replace", fail)
    with pytest.raises(PermissionError, match="interrupted"):
        scan(cfg, refresh=True)
    assert path.read_bytes() == before and list(path.parent.iterdir()) == [path]


def test_source_changed_during_scan(cfg, monkeypatch):
    parse = di.parse_library

    def changed(*args):
        (cfg.workspace / "库/extra.lib").write_bytes(fixture("X")[0])
        return parse(*args)

    monkeypatch.setattr(di, "parse_library", changed)
    with pytest.raises(LibraryError, match="changed"):
        scan(cfg, refresh=True)
    assert not di._cache_path(cfg).exists()


def test_same_filename_in_distinct_roots(cfg):
    second = cfg.workspace / "more"
    second.mkdir()
    other = second / "Test.LIB"
    other.write_bytes(fixture("B")[0])
    a = di.open_catalog(cfg, [second, "库"], build=BUILD, refresh=True)
    b = di.open_catalog(cfg, ["库", second, second], build=BUILD)
    assert b.cache == "hit" and a.search("B") == b.search("B")
    assert b.search("B", library="Test.LIB")["state"] == "ambiguous"
    assert b.search("B", library=str(other))["state"] == "single"


def test_idx_only_change_and_invalid_cached_record(cfg):
    before = scan(cfg, refresh=True)
    idx = cfg.workspace / "库/Test.IDX"
    idx.write_bytes(idx.read_bytes().replace(b"description", b"Description"))
    updated = scan(cfg, refresh=True)
    assert updated.cache == "stale" and updated.stored
    assert updated.search("B") != before.search("B")
    expected = updated.search("B")
    lib = next(iter(updated.libraries.values()))
    lib["devices"] = [[-1, "missing", None, []]]
    payload = di._encode({"manifest": updated.manifest, "libraries": updated.libraries})
    di._cache_path(cfg).write_bytes(di._digest(payload).encode() + b"\n" + payload)
    recovered = scan(cfg)
    assert recovered.cache == "corrupt" and recovered.search("B") == expected
    assert not recovered.search("missing")["matches"]
