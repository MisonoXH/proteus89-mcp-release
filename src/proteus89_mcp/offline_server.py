"""Private stdio server for offline schematic copies. Never starts Proteus."""

import argparse
import functools
import inspect
import json
from pathlib import Path
from typing import Annotated
from zipfile import BadZipFile

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field, StrictBool, TypeAdapter

from . import __version__
from .config import Settings
from .offline_actions import CONNECT, EDIT, PLACE, OfflineActions
from .offline_devices import PROFILES
from .offline_layout import (
    LIMIT,
    Branch,
    ComponentEdit,
    Connection,
    MultiPoint,
    Part,
    Rail,
    Tap,
)
from .offline_library import LibraryFiles
from .offline_records import ControlFiles, fingerprints, load_templates
from .server import _annotations
from .writer import WriterBusy

Job = Annotated[str, Field(pattern="^[a-f0-9]{32}$")]
Digest = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]
Parts = Annotated[list[Part], Field(min_length=1, max_length=LIMIT)]
Connections = Annotated[
    list[Connection | Branch | MultiPoint | Rail | Tap],
    Field(min_length=1, max_length=LIMIT),
]
Edits = Annotated[list[ComponentEdit], Field(min_length=1, max_length=LIMIT)]


class _OfflineServer(MCPServer):
    """Reject extra keys and JSON-string coercion before protocol parsing."""

    def __init__(self):
        super().__init__("proteus89-offline", version=__version__)
        self.fields = {}

    async def list_tools(self):
        tools = await super().list_tools()
        for item in tools:
            item.input_schema = {**item.input_schema, "additionalProperties": False}
        return tools

    async def call_tool(self, name, arguments, context=None):
        if name in self.fields:
            fields = self.fields[name]
            if not isinstance(arguments, dict) or set(arguments) - fields.keys():
                raise ToolError("Unexpected offline drawing argument")
            for key, value in arguments.items():
                try:
                    fields[key].validate_python(value, strict=True)
                except ValueError as exc:
                    raise ToolError(f"Invalid argument {key}: {exc}") from exc
        return await super().call_tool(name, arguments, context)


def create_offline_server(cfg, calibration_root, *, allow_copies=False):
    actions = OfflineActions(cfg, calibration_root, allow_copies=allow_copies)
    server = _OfflineServer()

    def tool(name, description, *, read_only=False):
        def register(fn):
            server.fields[name] = {
                k: TypeAdapter(p.annotation)
                for k, p in inspect.signature(fn).parameters.items()
            }

            @server.tool(
                name=name,
                description=description,
                structured_output=False,
                annotations=_annotations(read_only=read_only, idempotent=True),
            )
            @functools.wraps(fn)
            def call(*args, **kwargs):
                try:
                    return {"ok": True, **fn(*args, **kwargs)}
                except (
                    WriterBusy,
                    ValueError,
                    TypeError,
                    KeyError,
                    OSError,
                    BadZipFile,
                ) as exc:
                    return {
                        "ok": False,
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                        "hint": "Inspect the plan, prior task and any pending folder before retrying.",
                    }

            return call

        return register

    @tool(
        "proteus_offline_devices",
        "List locally reproducible devices, sources, pins, defaults and layout limits. "
        "Read only configured controls or registered library files. No GUI.",
        read_only=True,
    )
    def capabilities():
        return actions.capabilities()

    @tool(
        PLACE,
        "Preview devices in mm on a trusted blank or a previous offline job. "
        "RES and CAP allow 0, 90, 180 or 270 degrees counterclockwise. LED-RED uses 270 only. "
        "AT89C51 DIL40 uses 0 only. Hidden VCC and GND join their rails automatically. "
        "NOT uses 0 only, D input on the left and Q output on the right, with no package numbers. "
        "Omit both coordinates for automatic layout. "
        "Connect pairs, 3-7 free pins, tap a wire of the source job or add VCC/GND. Same rails merge. "
        "Review unconnected_inputs (unwired visible inputs only, independent of ERC), plan, conflicts, nets and "
        "missing calibrations. Repeat with confirm=true and expected_plan_sha256 for a new copy. No GUI.",
    )
    def place(
        devices: Parts,
        source_job_id: Job | None = None,
        connections: Connections | None = None,
        confirm: StrictBool = False,
        expected_plan_sha256: Digest | None = None,
    ):
        return actions.call(
            PLACE,
            devices=devices,
            connections=connections or (),
            source_job_id=source_job_id,
            confirm=confirm,
            expected_plan_sha256=expected_plan_sha256,
        )

    @tool(
        CONNECT,
        "Preview offline wires on an existing offline drawing job. Address visible pins by exact name "
        "or unique package number (U1.P2.0/A8 or U1.21). Chain NOT gates with U1.Q to U2.D. "
        "Hidden supplies have no wire contacts. "
        "Omit via for routing or give up to two bends in mm ([] for straight only). "
        "For a branch give three free pins on different devices and a junction {x_mm, y_mm}. "
        "For 3-7 pins provide pins in trunk-ends-first order. Optional junctions give one point per extra pin. "
        "For a tap specify a source wire_id from proteus_task_status, a free pin and junction strictly inside "
        "a segment. All taps use the original job. Inspect wire_splits, unconnected_inputs and nets. "
        "For power give pin, rail (VCC/GND) and symbol position. Same rails merge across the sheet. "
        "Repeat with confirm=true and expected_plan_sha256 to create a new copy. No GUI.",
    )
    def connect(
        source_job_id: Job,
        connections: Connections,
        confirm: StrictBool = False,
        expected_plan_sha256: Digest | None = None,
    ):
        return actions.call(
            CONNECT,
            source_job_id=source_job_id,
            connections=connections,
            confirm=confirm,
            expected_plan_sha256=expected_plan_sha256,
        )

    @tool(
        EDIT,
        "Preview edits to a previous offline job. Use reference plus value, position {x_mm, y_mm} "
        "or absolute angle (0, 90, 180, 270 counterclockwise about the anchor). Moving or "
        "rotating a connected device requires reroute_attached=true. "
        "Inspect component_changes, route_changes and unconnected_inputs, then confirm the digest for a new copy. "
        "Connections stay electrically identical.",
    )
    def edit(
        source_job_id: Job,
        edits: Edits,
        reroute_attached: StrictBool = False,
        confirm: StrictBool = False,
        expected_plan_sha256: Digest | None = None,
    ):
        return actions.call(
            EDIT,
            source_job_id=source_job_id,
            edits=edits,
            reroute_attached=reroute_attached,
            confirm=confirm,
            expected_plan_sha256=expected_plan_sha256,
        )

    @tool(
        "proteus_task_status",
        "Check job evidence and record_check separately. If record_check failed, do not open the old "
        "project. Preview a new copy from its verified plan. Current jobs include the logical wires "
        "with wire_id, source, target, points_mm, pins and rail.",
        read_only=True,
    )
    def status(job_id: Job):
        return actions.status(job_id)

    return server


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--workspace", type=Path, help="existing output workspace")
    sources = parser.add_mutually_exclusive_group(required=True)
    sources.add_argument(
        "--controls-dir", type=Path, help="directory of trusted local .pdsprj controls"
    )
    sources.add_argument(
        "--local-controls-dir",
        type=Path,
        help="verify locally prepared controls against registered 8.9 member fingerprints",
    )
    sources.add_argument(
        "--calibration-root", type=Path, help="legacy development control tree"
    )
    sources.add_argument(
        "--blank-project",
        type=Path,
        help="saved blank DEFAULT project for --library-dir",
    )
    parser.add_argument(
        "--library-dir",
        type=Path,
        help="explicit 8.9 LIBRARY directory for in-memory controls",
    )
    parser.add_argument(
        "--check-controls",
        action="store_true",
        help="verify local files and templates, print JSON and exit without starting a server",
    )
    parser.add_argument(
        "--models",
        nargs="+",
        choices=sorted(PROFILES),
        help="limit --check-controls with --blank-project to these models and their dependencies",
    )
    parser.add_argument(
        "--allow-copies", action="store_true", help="allow confirmed new copies only"
    )
    args = parser.parse_args(argv)
    if bool(args.blank_project) != bool(args.library_dir):
        parser.error("--blank-project and --library-dir must be supplied together")
    if args.models and not (args.check_controls and args.blank_project):
        parser.error("--models requires --check-controls and --blank-project")
    if args.check_controls and args.allow_copies:
        parser.error("--check-controls is read-only")
    if not args.check_controls and not args.workspace:
        parser.error("--workspace is required for stdio")
    try:
        if args.blank_project:
            controls = LibraryFiles(args.blank_project, args.library_dir)
        else:
            controls = ControlFiles(
                args.controls_dir or args.local_controls_dir or args.calibration_root,
                portable=args.calibration_root is None,
                local=args.local_controls_dir is not None,
            )
        if args.check_controls:
            blank, templates, missing = load_templates(
                controls, args.models or PROFILES
            )
            if isinstance(controls, LibraryFiles):
                details = {
                    "template_source": "local_library",
                    "requested_models": sorted(set(args.models or PROFILES)),
                    "controls": fingerprints(templates, blank),
                }
                ready = not missing
            else:
                files = controls.inventory()
                details = {"control_files": files}
                ready = not missing and all(
                    "error" not in row for row in files.values()
                )
            print(
                json.dumps(
                    {
                        "ready": ready,
                        **details,
                        "devices": sorted(templates),
                        "missing_calibrations": missing,
                    },
                    indent=2,
                )
            )
            return 0 if ready else 1
        root = args.workspace.resolve(strict=True)
        cfg = Settings(
            root,
            (root,),
            root / ".proteus-mcp",
            read_only=Settings.from_env().read_only,
        )
        server = create_offline_server(cfg, controls, allow_copies=args.allow_copies)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    server.run(transport="stdio")


if __name__ == "__main__":
    raise SystemExit(main())
