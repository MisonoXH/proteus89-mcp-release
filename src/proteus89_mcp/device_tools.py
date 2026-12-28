"""Opt-in, read-only library and project queries for Proteus 8.9."""

from pathlib import Path
from typing import Annotated
from zipfile import BadZipFile

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .calibration import BUILD
from .device_definitions import decode_definition, extract_project
from .device_index import _digest, _encode, _read_source, open_catalog
from .device_library import selected_records
from .discovery import discover_proteus

Model = Annotated[str, Field(min_length=1, max_length=64, pattern=r"\S")]
Filter = Annotated[str, Field(min_length=1, max_length=128, pattern=r"\S")]
Candidate = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]
Source = Annotated[str, Field(min_length=1, pattern=r"\S")]

QUERY_FIELDS = {
    "proteus_search_devices": {"model", "library", "package", "offset", "limit"},
    "proteus_device_info": {"model", "candidate_id", "project_path", "sdf_path"},
}


class DeviceQueryServer(MCPServer):
    """Enforce the advertised fields before the SDK can drop unknown arguments."""

    async def list_tools(self):
        tools = await super().list_tools()
        for item in tools:
            if item.name in QUERY_FIELDS:
                item.input_schema = {**item.input_schema, "additionalProperties": False}
        return tools

    async def call_tool(self, name, arguments, context=None):
        if name in QUERY_FIELDS:
            if set(arguments) - QUERY_FIELDS[name]:
                raise ToolError("Unexpected device query argument")
            # The SDK can pre-parse JSON-like strings before Pydantic validation.
            for key in ("offset", "limit"):
                if key in arguments and type(arguments[key]) is not int:
                    raise ToolError(f"{key} must be an integer")
        return await super().call_tool(name, arguments, context)


def _catalog(cfg):
    root = cfg.resolve(cfg.device_library, must_exist=True)
    if root != cfg.device_library or not root.is_dir():
        raise ValueError("Expected a fixed allowed Proteus library directory")
    install = discover_proteus(cfg.executable)
    if not install or install.file_version != BUILD:
        raise ValueError("Expected Proteus build " + BUILD)
    catalog = open_catalog(cfg, [root], build=BUILD)
    if not any(lib["kind"] == "device" for lib in catalog.libraries.values()):
        raise ValueError("No readable device library in the configured directory")
    return catalog


def _metadata(catalog):
    return {
        "build": BUILD,
        "inventory_sha256": _digest(_encode(catalog.manifest)),
        "partial": bool(catalog.errors),
        "library_errors": len(catalog.errors),
        "cache": catalog.cache,
        "write_enabled": False,
    }


def _definition(catalog, model, candidate_id):
    if catalog.errors:
        raise ValueError(
            "Incomplete library inventory. Resolve errors before selecting a candidate"
        )
    hits = [
        row
        for row in catalog.search(model)["matches"]
        if row["candidate_id"] == candidate_id
    ]
    if len(hits) != 1:
        raise ValueError("Unknown or stale candidate for this model. Search again")
    hit = hits[0]
    path = hit["library"]
    files = catalog.manifest["files"]
    index = catalog.libraries[path]["idx"]
    records = selected_records(
        _read_source(Path(path), files),
        _read_source(Path(index), files) if index else None,
        {hit["row"]: hit["model"]},
    )
    [(row, stamp, body)] = records
    if row != hit["row"]:
        raise ValueError("Unexpected device record")
    definition = decode_definition(hit["model"], stamp, body)
    return {
        "model": hit["model"],
        "candidate": hit,
        "definition_sha256": _digest(body),
        "variants": definition.variants,
        "symbol_pins": [
            {"name": pin.name, "number": pin.number, "direction": pin.direction}
            for pin in definition.pins
        ],
        "capabilities": ["search", "read_definition"],
        "limitations": [
            "symbol_pins_only" if definition.pins else "pin_layout_unverified",
            "requires_separate_placement_validation",
        ],
    }


def _project(cfg, catalog, model, project, sdf):
    result = extract_project(cfg, project, catalog, sdf_path=sdf)
    rows = [
        (key, record)
        for key, record in result["devices"].items()
        if key.strip().casefold() == model.strip().casefold()
    ]
    if len(rows) != 1:
        raise ValueError("Expected one matching model in the project")
    key, record = rows[0]
    return {
        "model": key,
        "source": result["source"],
        "project_sha256": result["project_sha256"],
        "sdf_sha256": result["sdf_sha256"],
        "evidence_id": result["evidence_id"],
        **{
            k: record[k]
            for k in (
                "count",
                "capabilities",
                "limitations",
                "definition_sha256",
                "packages",
                "match",
            )
            if k in record
        },
    }


def register(tool, cfg):
    # The directory is chosen by the server operator. Neither call accepts a
    # scan root, refresh flag, confirmation token or desktop action.
    @tool(
        "proteus_search_devices",
        "Search the configured local Proteus library by exact model, optionally filter by library or package. "
        "Inspect all conflicts and partial results. A match does not authorize placement.",
        read_only=True,
        idempotent=True,
    )
    def search(
        model: Model,
        library: Filter | None = None,
        package: Filter | None = None,
        offset: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=50)] = 20,
    ):
        catalog = _catalog(cfg)
        result = catalog.search(
            model.strip(),
            library=library.strip() if library else None,
            package=package.strip() if package else None,
        )
        matches = result["matches"]
        end = offset + limit
        return {
            **_metadata(catalog),
            **result,
            "matches": matches[offset:end],
            "total": len(matches),
            "next_offset": end if end < len(matches) else None,
        }

    @tool(
        "proteus_device_info",
        "Inspect a model using either a current candidate_id from proteus_search_devices or a project_path "
        "with optional logical sdf_path. Reports read capabilities only. Never places or simulates a part.",
        read_only=True,
        idempotent=True,
    )
    def info(
        model: Model,
        candidate_id: Candidate | None = None,
        project_path: Source | None = None,
        sdf_path: Source | None = None,
    ):
        if bool(candidate_id) == bool(project_path) or (
            sdf_path is not None and not project_path
        ):
            raise ValueError(
                "Supply either candidate_id or project_path. SDF requires a project"
            )
        catalog = _catalog(cfg)
        try:
            data = (
                _definition(catalog, model, candidate_id)
                if candidate_id
                else _project(cfg, catalog, model, project_path, sdf_path)
            )
        except (OSError, BadZipFile) as exc:
            raise ValueError("Cannot read device evidence: " + str(exc)) from exc
        return {**_metadata(catalog), **data}
