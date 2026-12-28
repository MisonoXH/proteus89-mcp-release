from __future__ import annotations

from pathlib import Path

import pytest

from proteus89_mcp.sdf import SdfFormatError, parse_sdf, read_sdf_file

FIXTURE = Path(__file__).parent / "fixtures" / "minimal.sdf"


def test_parse_valid_89_style_sdf() -> None:
    result = parse_sdf(FIXTURE.read_text(encoding="utf-8"))
    assert result.header == "ISIS SCHEMATIC DESCRIPTION FORMAT 8.0"
    assert result.metadata["design"] == "Tiny RC"
    assert result.metadata["author"] == "Test Author"
    assert result.counts == {"parts": 3, "nets": 2, "pin_endpoints": 4, "terminal_rows": 1}
    assert result.modeldefs == ["TESTITF : A=1,B=2"]
    assert result.parts["R1"].value == "1k"
    assert result.parts["C1"].value == "1u"
    assert result.parts["V1"].value == "DC 5V"
    assert result.parts["V1"].properties["NOTE"] == "contains, comma"
    assert result.parts["R1"].properties["PINSWAP"] == "1,2"
    net = result.nets[0]
    assert net.name == "NET_A"
    assert net.properties == {"EID": "3"}
    assert [pin.display for pin in net.pins] == ["R1.1", "C1.1"]
    gnd = result.nets[1]
    assert gnd.terminals == [{"name": "GND", "kind": "PT"}]
    assert [pin.display for pin in gnd.pins] == ["R1.2", "C1.2"]
    assert result.net_of("r1.1") is net
    assert result.net_of("R1.2") is gnd
    assert result.net_of("missing.1") is None
    compact = result.to_dict(include_details=False)
    assert "nets" not in compact and compact["counts"]["parts"] == 3


def test_parser_rejects_truncated_table() -> None:
    text = FIXTURE.read_text(encoding="utf-8").replace("*NETLIST,2", "*NETLIST,3")
    with pytest.raises(SdfFormatError, match="Unexpected end|endpoint|declares"):
        parse_sdf(text)


def test_parser_rejects_wrong_part_count() -> None:
    text = FIXTURE.read_text(encoding="utf-8").replace("*PARTLIST,3", "*PARTLIST,4")
    with pytest.raises(SdfFormatError, match="Expected \\*NETLIST|Malformed|Unexpected"):
        parse_sdf(text)


def test_parser_rejects_bad_endpoint_shape() -> None:
    text = FIXTURE.read_text(encoding="utf-8").replace("R1,PS,1", "R1,PS,1,EXTRA")
    with pytest.raises(SdfFormatError, match="Unsupported net endpoint row"):
        parse_sdf(text)


def test_parser_rejects_trailing_nonblank_text() -> None:
    text = FIXTURE.read_text(encoding="utf-8") + "junk after the tables\n"
    with pytest.raises(SdfFormatError, match="Unexpected trailing content"):
        parse_sdf(text)


def test_parser_requires_header() -> None:
    with pytest.raises(SdfFormatError, match="missing expected header|Not an ISIS"):
        parse_sdf("hello\n")


def test_read_sdf_file_handles_utf8_signature(tmp_path: Path) -> None:
    source = FIXTURE.read_text(encoding="utf-8").replace("Tiny RC", "RC 中文")
    path = tmp_path / "utf8.sdf.txt"
    path.write_text(source, encoding="utf-8-sig")
    result = read_sdf_file(path)
    assert result.metadata["design"] == "RC 中文"
    assert result.encoding == "utf-8-sig"
    assert result.source_sha256


def test_read_sdf_file_handles_gb18030_fallback(tmp_path: Path) -> None:
    source = FIXTURE.read_text(encoding="utf-8").replace("Tiny RC", "中文电路")
    path = tmp_path / "gbk.sdf.txt"
    path.write_bytes(source.encode("gb18030"))
    result = read_sdf_file(path)
    assert result.metadata["design"] == "中文电路"
    assert result.encoding == "gb18030"

