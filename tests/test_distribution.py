"""Offline checks of the distributed Python releases. No external projects required."""
import base64
import csv
from email.parser import BytesParser
import hashlib
import io
import json
from pathlib import Path
import re
from zipfile import ZipFile

import pytest


ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
CURRENT = re.search(
    r'__version__ = "([^"]+)"',
    (ROOT / "src/proteus89_mcp/__init__.py").read_text(encoding="utf-8"),
)[1]
DIGESTS = {
    "1.0.0": [
        "4948fb4bf8688b912ac2f0d04213f194dc296060c29bc3e40f3e2404144d5902",
        "5fe02972813a0c280fecb50232ce8ed2844d270dd3cdbcdd2221fdfc0823a139"
    ],
    "1.1.0": [
        "183591a767909ea69c037fdf3704e6d6bf3f8fc8f4275fcfcc15690f366bd04c",
        "7c8d7d9091ea3b9fe1e8578e606a04a1ac1d820608624c5458ac6ffeb0b263d1"
    ],
    "1.2.0": [
        "1c95b0fcbad2914f0b88693e0cb108b105cf0e268a1528f643f70bfe354d8987",
        "c495c2f20f86665ee8301084bd4c692f9daed6d41b8efe4ad7d26f2afa4a5be4"
    ]
}


def checksum_line(raw):
    # Git for Windows may use CRLF while the archive stores LF.
    digest, name = raw.decode("ascii").split()
    assert re.fullmatch("[a-f0-9]{64}", digest)
    return digest, name


@pytest.mark.parametrize("eol", [b"\n", b"\r\n"])
def test_checksum_line(eol):
    digest = "9" * 64
    assert checksum_line(digest.encode() + b"  wheel.whl" + eol) == (digest, "wheel.whl")


@pytest.mark.parametrize("version", DIGESTS)
def test_release(version):
    whl = f"proteus89_mcp-{version}-py3-none-any.whl"
    bundle = f"proteus89-mcp-{version}.zip"
    for name, expected in zip((bundle, whl), DIGESTS[version], strict=True):
        assert hashlib.sha256((DIST / name).read_bytes()).hexdigest() == expected
        assert checksum_line((DIST / (name + ".sha256")).read_bytes()) == (expected, name)

    copies = {
        "RELEASE.md": "RELEASE.md" if version == CURRENT else f"docs/install-{version}.md",
        "LICENSE": "LICENSE",
        "NOTICE.md": "NOTICE.md",
        "mcp-config.example.json": f"examples/mcp-config.{version}.json",
    }
    if version in {"1.1.0", "1.2.0"}:
        copies["device-queries-1.1.json"] = "docs/device-queries-1.1.json"
    if version == "1.2.0":
        copies["mcp-config.example.json"] = "examples/mcp-config.1.2.json"
        copies["mcp-config.offline.json"] = "examples/mcp-config.offline.json"
        copies["offline-tools-1.2.json"] = "docs/offline-tools-1.2.json"
        for case in ("rc", "rc-edit", "rc-taps", "at89c51", "led-branch", "not-chain"):
            copies[f"offline-{case}.json"] = f"examples/offline-{case}.json"
    with ZipFile(DIST / bundle) as z:
        assert z.testzip() is None
        assert sorted(z.namelist()) == sorted([whl, whl + ".sha256", *copies])
        assert z.read(whl) == (DIST / whl).read_bytes()
        assert checksum_line(z.read(whl + ".sha256")) == (DIGESTS[version][1], whl)
        for name, file in copies.items():
            assert z.read(name).decode().splitlines() == (ROOT / file).read_text("utf8").splitlines()
        config = json.loads(z.read("mcp-config.example.json"))
        guide = z.read("RELEASE.md").decode()
        assert config == json.loads(guide.split("\x60\x60\x60json", 1)[1].split("\x60\x60\x60", 1)[0])
        server = config["mcpServers"]["proteus89"]
        assert server["args"] == ["-I", "-B", "-X", "utf8", "-m", "proteus89_mcp"]
        env = server["env"]
        assert env["PROTEUS_MCP_READ_ONLY"] == "1"
        if version == "1.1.0":
            assert ".venv-1.1.0" in server["command"]
            assert env["PROTEUS_MCP_DEVICE_LIBRARY"] == env["PROTEUS_MCP_ALLOWED_ROOTS"]
        if version == "1.2.0":
            offline = json.loads(z.read("mcp-config.offline.json"))["mcpServers"]["proteus89-offline"]
            assert offline["command"] == server["command"]
            assert offline["env"] == {"PROTEUS_MCP_READ_ONLY": "1"}
            assert "--allow-copies" not in offline["args"]
            assert offline["args"][5] == "proteus89_mcp.offline_server"
            assert offline["args"][6::2] == ["--workspace", "--blank-project", "--library-dir"]
        if version in {"1.1.0", "1.2.0"}:
            tools = json.loads(z.read("device-queries-1.1.json"))["tools"]
            assert [t["name"] for t in tools] == ["proteus_search_devices", "proteus_device_info"]
            for tool in tools:
                assert tool["annotations"]["readOnlyHint"]
                assert not tool["annotations"]["destructiveHint"]
                assert tool["inputSchema"]["additionalProperties"] is False


@pytest.mark.parametrize("version", DIGESTS)
def test_wheel(version):
    with ZipFile(DIST / f"proteus89_mcp-{version}-py3-none-any.whl") as z:
        assert z.testzip() is None
        prefix = f"proteus89_mcp-{version}.dist-info/"
        assert all(
            name.startswith(prefix) or (name.startswith("proteus89_mcp/") and name.endswith(".py"))
            for name in z.namelist()
        )
        metadata = BytesParser().parsebytes(z.read(prefix + "METADATA"))
        assert metadata["Name"] == "proteus89-mcp"
        assert metadata["Version"] == version
        assert metadata["License-Expression"] == "MIT"
        for file in ("LICENSE", "NOTICE.md"):
            assert z.read(prefix + "licenses/" + file).decode().splitlines() == (
                ROOT / file
            ).read_text("utf8").splitlines()
        record = prefix + "RECORD"
        rows = list(csv.reader(io.StringIO(z.read(record).decode())))
        assert sorted(row[0] for row in rows) == sorted(z.namelist())
        assert len(set(z.namelist())) == len(rows)
        for name, expected, size in rows:
            if name == record:
                assert expected == size == ""
                continue
            data = z.read(name)
            actual = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=")
            assert expected == "sha256=" + actual.decode("ascii")
            assert int(size) == len(data)
        if version == CURRENT:
            src = ROOT / "src"
            modules = {p.relative_to(src).as_posix(): p for p in (src / "proteus89_mcp").rglob("*.py")}
            assert set(modules) == {name for name in z.namelist() if name.endswith(".py")}
            for name, path in modules.items():
                assert z.read(name).replace(b"\r\n", b"\n") == path.read_bytes().replace(b"\r\n", b"\n")
