"""Plan the six published requests without Proteus, libraries or project files."""

import asyncio
import json
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from proteus89_mcp.circuit_builder import checked_layout, edit_ir, plan_ir
from proteus89_mcp.config import Settings
from proteus89_mcp.offline_actions import _unconnected_inputs
from proteus89_mcp.offline_server import (
    Connections,
    Edits,
    Parts,
    create_offline_server,
    main,
)

ROOT = Path(__file__).resolve().parents[1]


def request(case):
    data = json.loads((ROOT / "examples" / f"offline-{case}.json").read_bytes())
    assert "confirm" not in data and "expected_plan_sha256" not in data
    return data


def plan(case, source=None):
    data = request(case)
    if source is not None:
        assert data.pop("source_job_id") == "<RC_JOB_ID>"
    assert set(data) == {"devices", "connections"}
    draft, issues = plan_ir(
        TypeAdapter(Parts).validate_python(data["devices"], strict=True),
        TypeAdapter(Connections).validate_python(data["connections"], strict=True),
        source=source,
    )
    assert not issues
    return draft


@pytest.mark.parametrize(
    "case,pins,nets,undriven",
    [
        ("rc", 8, 4, []),
        ("led-branch", 6, 3, []),
        ("at89c51", 48, 40, ["U1.XTAL1"]),
        ("not-chain", 6, 4, ["U1.D"]),
    ],
)
def test_named_examples(case, pins, nets, undriven):
    layout = checked_layout(plan(case))
    assert len(layout["nets"]) == nets
    assert sum(map(len, layout["nets"])) == pins
    assert _unconnected_inputs(layout) == undriven


def test_taps_and_rotations_are_independent_edits_of_the_same_rc():
    original = plan("rc")
    before = checked_layout(original)
    branched = checked_layout(plan("rc-taps", original))
    assert len(branched["junctions_10nm"]) == 2
    assert len(branched["nets"]) == 6 and len(branched["routes"]) == 10
    assert ["C1.2", "C2.2", "C3.1", "R3.1"] in branched["nets"]

    edit = request("rc-edit")
    assert edit["source_job_id"] == "<RC_JOB_ID>" and edit["reroute_attached"] is True
    changes = TypeAdapter(Edits).validate_python(edit["edits"], strict=True)
    blocked, issues = edit_ir(original, changes)
    assert blocked is None and issues
    rotated, issues = edit_ir(original, changes, reroute_attached=True)
    assert not issues
    after = checked_layout(rotated)
    assert after["nets"] == before["nets"] and after["routes"] != before["routes"]
    assert checked_layout(original) == before


def test_public_offline_contract_and_missing_controls(tmp_path, capsys):
    cfg = Settings(tmp_path, (tmp_path,), tmp_path / ".proteus-mcp", read_only=True)
    server = create_offline_server(cfg, tmp_path)
    assert server.name == "proteus89-offline"
    tools = asyncio.run(server.list_tools())
    spec = json.loads((ROOT / "docs/offline-tools-1.2.json").read_bytes())
    assert spec["tools"] == [
        t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in tools
    ]
    assert {t.name: t.annotations.read_only_hint for t in tools} == {
        "proteus_offline_devices": True,
        "proteus_task_status": True,
        "proteus_place_devices": False,
        "proteus_connect_pins": False,
        "proteus_edit_devices": False,
    }
    assert main(["--controls-dir", str(tmp_path), "--check-controls"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert not data["ready"] and not data["devices"]
    assert not list(tmp_path.iterdir())
