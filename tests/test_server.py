from __future__ import annotations

import asyncio
import json
from pathlib import Path

from proteus89_mcp.config import Settings
from proteus89_mcp.server import create_server


def _settings(tmp_path: Path, *, read_only: bool = False) -> Settings:
    return Settings(
        workspace=tmp_path,
        allowed_roots=(tmp_path,),
        artifact_dir=tmp_path / "artifacts",
        read_only=read_only,
    )


def test_server_registers_tools_and_status_works_without_target(tmp_path: Path) -> None:
    server = create_server(_settings(tmp_path))

    async def scenario() -> None:
        tools = await server.list_tools()
        names = {tool.name for tool in tools}
        assert len(tools) == 35
        assert {"proteus_doctor", "proteus_open", "proteus_attach", "proteus_screenshot",
                "proteus_click", "proteus_hover", "proteus_keys", "proteus_type", "proteus_menu",
                "proteus_save", "proteus_export_netlist", "proteus_set_properties",
                "proteus_simulation", "proteus_step", "proteus_read_netlist", "proteus_project_info",
                "proteus_inspect", "proteus_status", "proteus_close", "proteus_list_graphs",
                "proteus_read_graph_cache", "proteus_capture_waveform", "proteus_read_waveform",
                "proteus_replace_firmware", "proteus_validate_hex", "proteus_generate_circuit", "proteus_place_probes",
                "proteus_append_graph_expressions", "proteus_task_status",
                "proteus_rollback", "proteus_recover_dialog", "proteus_verify_chaser",
                "proteus_validate_circuit", "proteus_verify_rc", "proteus_verify_reopened_chaser"} == names
        by_name = {tool.name: tool for tool in tools}
        click = by_name["proteus_click"].input_schema
        assert set(click["required"]) == {"snapshot_id", "x", "y"}
        assert click["properties"]["button"]["enum"] == ["left", "right"]
        assert "dwell_ms" in click["properties"]
        hover = by_name["proteus_hover"].input_schema
        assert set(hover["required"]) == {"snapshot_id", "x", "y"}
        type_schema = by_name["proteus_type"].input_schema
        assert type_schema["properties"]["via_clipboard"]["default"] is False
        inspect_schema = by_name["proteus_inspect"].input_schema["properties"]
        assert {"include_menus", "compact", "include_controls", "include_widgets"} <= set(inspect_schema)
        assert inspect_schema["include_menus"]["default"] is False
        export = by_name["proteus_export_netlist"].input_schema
        assert {"output", "include_details"} <= set(export["properties"])
        # Descriptions should carry the safety-critical guidance to the model.
        assert "snapshot" in by_name["proteus_screenshot"].description.lower()
        assert "heuristic" in by_name["proteus_simulation"].description.lower()

        result = await server.call_tool("proteus_status", {})
        assert result.is_error is False
        payload = json.loads(next(block.text for block in result.content if block.type == "text"))
        assert payload["ok"] is True
        assert payload["target"] is None
        assert payload["workspace"] == str(tmp_path.resolve())

    asyncio.run(scenario())


def test_read_only_error_is_returned_as_structured_tool_content(tmp_path: Path) -> None:
    server = create_server(_settings(tmp_path, read_only=True))

    async def scenario() -> None:
        result = await server.call_tool("proteus_set_properties", {
            "updates": {"R1": {"VALUE": "7k5"}},
        })
        assert result.is_error is False  # actionable tool error, not a protocol error
        payload = json.loads(next(block.text for block in result.content if block.type == "text"))
        assert payload["ok"] is False
        assert payload["error_type"] == "ControllerError"
        assert "read-only" in payload["error"].lower()
        assert "PROTEUS_MCP_READ_ONLY" in payload["hint"]

    asyncio.run(scenario())
