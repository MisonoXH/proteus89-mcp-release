"""Small synthetic definitions only. No commercial project files or desktop."""

import struct
from dataclasses import replace
from types import SimpleNamespace

import pytest

from proteus89_mcp import device_definitions as dd
from proteus89_mcp.config import ConfigurationError, Settings
from proteus89_mcp.device_library import LibraryError, selected_records
from proteus89_mcp.symbols import SymbolPin


def record():
    text = b"{*DEVICE}\nPREFIX=X\n{*PROPDEFS}\n{VALUE=Title,STRING}\n{*COMPONENT}\n{VALUE=10}\n*PINOUT PK\n{VALUE=wrong}\n\0"
    pin = struct.pack("<B3xiihH", 1, 0, 0, 0, 0) + b"$PINDEFAULT\0A\0" + b"1\0"
    extent = 24 + len(pin)
    return (
        struct.pack("<IIHHHHII", extent + 4 + len(text), extent, 1, 0, 1, 1, 8, 0)
        + pin
        + struct.pack("<I", len(text))
        + text
    )


def definition():
    return dd.embedded_definition(b"\x01Xtime" + record(), "X")


def hit(number=0):
    return {
        "library": "Test.lib",
        "row": number,
        "candidate_id": str(number),
        "sha256": "abc",
        "packages": ["PK"],
        "index": "checked",
    }


def test_bounded_record_and_defaults():
    d = definition()
    assert d.defaults == {"VALUE": "10"} and d.device == {"PREFIX": "X"}
    assert d.pins == (SymbolPin("A", (-508000, 0), "input", "1"),)
    with pytest.raises(ValueError, match="missing"):
        dd.embedded_definition(b"unrelated", "X")
    with pytest.raises(ValueError, match="ambiguous"):
        dd.embedded_definition((b"\x01Xtime" + record()) * 2, "X")
    with pytest.raises(ValueError, match="span"):
        dd.decode_definition("X", b"time", record()[:-1])
    with pytest.raises(ValueError, match="text"):
        dd.decode_definition("X", b"time", record()[:-1] + b"!")


def test_recheck_library_row():
    data = b"DEVICE LIBRARY\x1a\0" + struct.pack("<4I", 400, 1, 1, 0)
    data += struct.pack("<64sI4s8x", b"X", 112, b"time") + record()
    assert list(selected_records(data, None, {0: "X"})) == [(0, b"time", record())]
    for rows in [{0: "Y"}, {1: "X"}, {-1: "X"}]:
        with pytest.raises(LibraryError):
            list(selected_records(data, None, rows))


def test_same_name_not_sufficient_and_ties_never_select_first():
    d = definition()
    same = replace(d, body=b"other drawing")
    weaker = replace(same, stamp=b"abcd")
    assert dd.compare_definition(d, same)["level"] == "corroborated"
    assert dd.compare_definition(d, weaker)["level"] == "name_only"
    assert (
        dd._match(d, [(hit(), same), (hit(1), weaker)], False)["state"]
        == "corroborated"
    )
    assert dd._match(d, [(hit(), d), (hit(1), d)], False)["state"] == "ambiguous"
    assert dd._match(d, [(hit(), d)], True)["state"] == "partial"
    assert dd._match(d, [(hit(), d)], False, ["OTHER"])["state"] == "package_conflict"
    assert dd._match(d, [], False)["state"] == "project_only"


def test_legacy_display_never_becomes_an_alias():
    pins = tuple(SymbolPin(f"D{i}", (i, 0), "input") for i in (3, 2, 1, 0))
    old = replace(
        definition(),
        model="7SEG",
        pins=pins,
        variants=17,
        device={"ACTIVE": "7SEG,16"},
        defaults={"PRIMITIVE": "DIGITAL,RTDPROBE"},
    )
    lead = replace(old, model="7SEG-BCD")
    assert dd.compare_definition(old, lead)["level"] == "legacy_lead"
    for bad in [
        replace(lead, device={"ACTIVE": "7SEG_GREEN,16"}),
        replace(lead, pins=pins[::-1]),
        replace(lead, variants=2),
        replace(lead, defaults={}),
        replace(lead, model="OTHER"),
    ]:
        assert dd.compare_definition(old, bad)["level"] == "different"


MAP = b"*PINOUT X\nELEMENTS=2\nPINS=4\nIP A = 1,3\nPP (VCC) = 4\nPP (GND) = 2\n\0"
PART = {
    "effective_reference": "U1:B",
    "device_definition_source": {"pinout_offset": 0, "elements": 2, "pins": 4},
}


def test_unit_b_uses_second_column_not_symbol_number():
    columns = dd._unit_map(MAP, "X", PART)
    rows = [{"name": k, "number": n, "hidden": h} for k, (n, h) in columns[1].items()]
    assert dd._pin_check(PART, rows, definition(), columns) == (True, "B")
    rows[0]["number"] = "1"
    assert dd._pin_check(PART, rows, definition(), columns) == (False, "B")
    assert not dd._pin_check(PART, rows[:-1], definition(), columns)[0]


@pytest.mark.parametrize(
    "bad",
    [
        MAP * 2,
        MAP.replace(b"1,3", b"1,1"),
        MAP.replace(b"1,3", b"1"),
        MAP.replace(b"VCC", b"GND"),
    ],
)
def test_bad_unit_map(bad):
    with pytest.raises(ValueError):
        dd._unit_map(bad, "X", PART)


def test_duplicate_units_and_mixed_rails():
    def unit(letter, rail="VCC"):
        return {
            "sheet": 0,
            "unit": letter,
            "reference": "U1:" + letter,
            "package": "PK",
            "elements": 2,
            "pins_checked": True,
            "pins": [{"name": "VCC", "hidden": True, "number": "4"}],
            "sdf": {"parts": [{"power_nets": {"VCC": rail}}]},
        }

    assert dd._packages([unit("A"), unit("B")])[0]["shared_power"] == {"VCC": "4"}
    assert not dd._packages([unit("A")])[0]["complete"]
    assert not dd._packages([unit("A"), unit("A")])[0]["consistent"]
    assert not dd._packages([unit("A"), unit("B", "GND")])[0]["consistent"]


def test_hidden_mcu_supply_is_not_a_visible_pin():
    d = replace(
        definition(), model="AT89C51", pins=(SymbolPin("GND", (0, 0), "power", "20"),)
    )
    rows = [{"name": "GND", "number": "20", "hidden": True}]
    part = {"effective_reference": "U1"}
    assert dd._pin_check(part, rows, d, None)[0]
    rows[0]["hidden"] = False
    assert not dd._pin_check(part, rows, d, None)[0]


def test_sdf_uses_flattened_reference_and_effective_value():
    component = {"id": "s1:o1", "device": "RES", "properties": {}}
    pin = {"name": "1", "hidden": False}
    endpoint = SimpleNamespace(reference="U1_R1", section="PS", pin="1")
    netlist = SimpleNamespace(
        parts={"U1_R1": SimpleNamespace(device="RES", value="5k")},
        nets=[SimpleNamespace(name="N", pins=[endpoint])],
    )
    flat = [{"component_id": "s1:o1", "reference": "U1_R1", "effective_value": "5k"}]
    assert dd._sdf_check(netlist, component, [pin], flat)["state"] == "checked"
    assert dd._sdf_check(netlist, component, [pin], [])["state"] == "not_flat_part"
    endpoint.section = "PP"
    assert dd._sdf_check(netlist, component, [pin], flat)["state"] == "different"


@pytest.mark.parametrize(
    "field", ["diagnostics", "unknown_records", "terminals", "wires"]
)
def test_nonclean_context_does_not_extract_template(field):
    ir = SimpleNamespace(
        diagnostics=[],
        unknown_records=[],
        terminals=[],
        wires=[],
        sheets=[{"name": "CCT000"}],
        components=[],
    )
    setattr(ir, field, [1])
    templates, blocked = dd._template_check(b"", None, ir)
    assert not templates and blocked


def test_invalid_files_and_paths_are_rejected(tmp_path):
    cfg = Settings(tmp_path, (tmp_path,), tmp_path, read_only=True)
    file = tmp_path / "source.invalid.pdsprj"
    file.touch()
    with pytest.raises(ValueError, match="authorized"):
        dd._snapshot(cfg, file)
    with pytest.raises(ConfigurationError, match="outside"):
        dd._snapshot(cfg, tmp_path.parent)


@pytest.fixture
def device_client(tmp_path, monkeypatch):
    import asyncio
    import json

    from proteus89_mcp import device_tools
    from proteus89_mcp.server import create_server

    root = tmp_path / "lib"
    root.mkdir()
    data = b"DEVICE LIBRARY\x1a\0" + struct.pack("<4I", 400, 1, 1, 0)
    data += struct.pack("<64sI4s8x", b"X", 112, b"time") + record()
    (root / "A.LIB").write_bytes(data)
    monkeypatch.setattr(
        device_tools,
        "discover_proteus",
        lambda _: SimpleNamespace(file_version=device_tools.BUILD),
    )
    monkeypatch.setenv("PROTEUS_MCP_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("PROTEUS_MCP_ALLOWED_ROOTS", str(tmp_path))
    monkeypatch.setenv("PROTEUS_MCP_DEVICE_LIBRARY", str(root))
    monkeypatch.setenv("PROTEUS_MCP_READ_ONLY", "1")
    server = create_server(Settings.from_env())

    def call(tool, model="X", **kwargs):
        result = asyncio.run(
            server.call_tool("proteus_" + tool, {"model": model, **kwargs})
        )
        assert not result.is_error
        return json.loads(result.content[0].text)

    yield root, server, call
    assert not (tmp_path / ".proteus-mcp").exists()


def test_optional_query_tools(device_client):
    import asyncio

    root, server, call = device_client
    tools = asyncio.run(server.list_tools())
    assert len(tools) == 37
    for name in ("proteus_search_devices", "proteus_device_info"):
        query = next(t for t in tools if t.name == name)
        assert query.annotations.read_only_hint and query.annotations.idempotent_hint
        assert (
            not {"root", "refresh", "confirm"} & query.input_schema["properties"].keys()
        )
    hit = call("search_devices", " x ")
    assert hit["state"] == "single" and not hit["partial"]
    candidate = hit["matches"][0]["candidate_id"]
    info = call("device_info", candidate_id=candidate)
    assert info["ok"] and not info["write_enabled"]
    assert info["symbol_pins"][0]["name"] == "A"
    assert info["inventory_sha256"] == hit["inventory_sha256"]
    assert "native_place" not in info["capabilities"]
    path = root / "A.LIB"
    path.write_bytes(path.read_bytes().replace(b"time", b"test"))
    stale = call("device_info", candidate_id=candidate)
    assert not stale["ok"] and "stale" in stale["error"]


def test_optional_search_never_resolves_ambiguity_by_pagination(device_client):
    root, _, call = device_client
    (root / "B.LIB").write_bytes((root / "A.LIB").read_bytes())
    page = call("search_devices", limit=1)
    assert page["total"] == 2 and page["state"] == "ambiguous"
    assert len(page["matches"]) == page["next_offset"] == 1
    other = call("search_devices", offset=page["next_offset"])
    assert other["matches"] != page["matches"] and other["next_offset"] is None
    assert call("search_devices", library="B.LIB")["state"] == "single"
    candidate = page["matches"][0]["candidate_id"]
    assert not call("device_info", candidate_id=candidate, project_path="other.pdsprj")[
        "ok"
    ]
    assert not call("device_info", candidate_id=candidate, sdf_path="net.SDF")["ok"]
    (root / "B.LIB").write_bytes(b"truncated")
    assert call("search_devices")["partial"]
    assert not call("device_info", candidate_id=candidate)["ok"]


def test_optional_query_paths_are_confined(device_client, tmp_path):
    from proteus89_mcp.device_tools import _catalog

    _, _, call = device_client
    assert "outside" in call("device_info", project_path="../example.pdsprj")["error"]
    cfg = Settings(
        tmp_path, (tmp_path,), tmp_path / "artifacts", device_library=tmp_path.parent
    )
    with pytest.raises(ConfigurationError, match="outside"):
        _catalog(cfg)


def test_candidate_contract_matches_published_definition(device_client):
    import asyncio
    import json
    from pathlib import Path

    from proteus89_mcp.device_tools import QUERY_FIELDS

    _, server, _ = device_client
    snapshot = Path(__file__).resolve().parents[1] / "docs/device-queries-1.1.json"
    tools = [
        t.model_dump(mode="json", by_alias=True, exclude_none=True)
        for t in asyncio.run(server.list_tools())
        if t.name in QUERY_FIELDS
    ]
    assert {"tools": tools} == json.loads(snapshot.read_bytes())
    for tool in tools:
        schema = tool["inputSchema"]
        assert set(schema["properties"]) == QUERY_FIELDS[tool["name"]]
        assert schema["additionalProperties"] is False


@pytest.mark.parametrize(
    "bad",
    [
        {"model": "  "},
        {"limit": True},
        {"offset": False},
        {"limit": "2"},
        {"limit": 51},
        {"limit": 0},
        {"offset": -1},
        {"offset": 2.5},
        {"refresh": True},
        {"root": "."},
        {"library": " "},
        {"package": " "},
    ],
)
def test_query_schema_rejects_unsafe_or_coerced_inputs(device_client, bad):
    from mcp.server.mcpserver.exceptions import ToolError

    _, _, call = device_client
    with pytest.raises(ToolError):
        call("search_devices", **bad)


def test_reserved_details_and_bad_project(device_client, tmp_path):
    from mcp.server.mcpserver.exceptions import ToolError

    _, _, call = device_client
    for args in (
        {"confirm": True},
        {"candidate_id": "invalid"},
        {"project_path": " "},
        {"sdf_path": "  "},
    ):
        with pytest.raises(ToolError):
            call("device_info", **args)
    assert not call("device_info")["ok"]
    bad = tmp_path / "broken.pdsprj"
    bad.write_bytes(b"bad archive")
    assert not call("device_info", project_path=bad.name)["ok"]
    assert bad.read_bytes() == b"bad archive"


def test_library_filter_and_last_page(device_client):
    root, _, call = device_client
    search = call("search_devices", model=" x ", library=" a.lib ", limit=1)
    assert search["query"] == "x" and search["total"] == 1 and not search["partial"]
    assert search["next_offset"] is None
    end = call("search_devices", offset=1)
    assert (
        end["matches"] == [] and end["state"] == "single" and end["next_offset"] is None
    )
    assert call("search_devices", model="none")["state"] == "not_found"
    assert not call(
        "device_info", model="Y", candidate_id=search["matches"][0]["candidate_id"]
    )["ok"]
    (root / "A.LIB").rename(root / "A.txt")
    assert not call("search_devices")["ok"]
