"""MCP tool surface for the Proteus 8.9 SP2 server."""

from __future__ import annotations

import functools
import inspect
import traceback
from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Image, MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field, StrictBool

from . import (
    __version__,
    capture,
    chaser_review,
    checkpoints,
    circuit_review,
    design,
    mcu,
    rc_review,
    recovery,
    reopened,
    stepping,
)
from .config import ConfigurationError, Settings
from .controller import Controller, ControllerError
from .diagnostics import diagnose
from .p2_results import P2Check
from .project import ProjectFormatError
from .sdf import SdfFormatError
from .sessions import Coordinator
from .winapi import WinApiError
from .writer import WriterBusy

INSTRUCTIONS = """\
Unofficial MCP server for Labcenter Proteus 8 Professional 8.9 SP2 on Windows.

First call proteus_doctor (environment/version) and proteus_status. This server drives a real,
licensed, visible Proteus desktop. It is not an official Labcenter API and does not emulate SPICE.
Open or attached sessions reserve the Windows user profile until close or detach. Check
proteus_task_status(job_id) before reusing results. Task success and freshness are separate.
Use expected_job_id on open/capture for a previous drawing output, on read_waveform for
a capture, or on set_properties/save for a successful task on the same live revision.
For failures inspect failure_bundle and proteus_task_status first. Never replay input automatically.
Only a verified compiler dialog can be cancelled via proteus_recover_dialog. Preview
proteus_rollback against a recorded save after closing Proteus before confirming restoration.

Safe workflow:
1. Prefer proteus_open on a project COPY inside PROTEUS_MCP_ALLOWED_ROOTS. Use proteus_attach only
   to work with an already-open instance. Read proteus_inspect and proteus_screenshot before acting.
2. Use semantic tools when possible: proteus_set_properties for ASCII properties/values,
   proteus_export_netlist for a native logical SDF and connectivity read-back, proteus_save to persist.
   set_properties now derives a REF+DEVICE(+VALUE/PACKAGE) ADI guard and, by default, verifies the ENTIRE
   native SDF before/after: verified=true means all other parts, nets and document blocks are unchanged.
   If that isolation check fails, it attempts one native Undo and returns ok=false with details.
3. proteus_simulation controls start/pause/resume/stop. It reads the animation pane and Debug menu.
   simulation_time_s is displayed simulation time or null. Never substitute elapsed wall time.
4. Low-level proteus_click, proteus_keys and proteus_type require a fresh snapshot_id from
   proteus_screenshot. Tokens are single-use, expire, and are rejected if the window moves/changes.
   Coordinates are integer pixels relative to the returned image (origin top-left). After any input,
   take a new screenshot. Never automatically retry an input that may already have been dispatched.
   The server is per-monitor-v2 DPI-aware: image and window rectangles are physical pixels, and
   proteus_hover/proteus_click move the real pointer. Proteus Qt dialogs (New Project wizard,
   Pick Devices) are visible target windows too: use proteus_inspect to find them, then
   proteus_screenshot(scope="dialog" or "active"). Selecting a device from the DEVICES list often
   needs a first canvas click to arm the magenta preview and a SECOND click at the grid point to
   commit; verify with a new screenshot and netlist. A right click cancels placement.
5. Low-level input and menu commands may change or discard edits. Unexpected dialogs are never
   auto-confirmed; inspect them first. proteus_export_netlist resolves its own native Netlist
   Compiler / Save Text dialogs and closes the temporary NETLIST viewer.

Use proteus_generate_circuit or proteus_place_probes to preview a drawing, then confirm with
expected_sha256 set to the preview project_sha256 to create a new file in the artifact directory.
These tools use local calibrated symbols. Neither starts simulation nor modifies the original.
Use proteus_validate_hex with device AT89C51 or AT89C52 before generating a board or using
proteus_replace_firmware to create a new project copy. On generated boards use p2_check
or, for ports=true, port_checks keyed by P0 through P3 during capture or replay. Inspect
each port's status and issues separately from capture integrity.
Use proteus_validate_circuit for offline comparison against an expected whole-design SDF.
For a 1000 ohm, 10000 nF, 5 V RC drawing, use proteus_verify_rc with its drawing job_id.
For a default 12 or 6 MHz AT89C51 chaser, call proteus_verify_chaser with the generated
project_path and drawing job_id as expected_job_id. It checks archived native data only.
Use its returned job_id and directory for guarded proteus_read_waveform replay.

Waveforms use a separate workflow with no open target. Use proteus_list_graphs and
proteus_read_graph_cache for stored samples. For a trusted project, preview proteus_capture_waveform
and review its graph and project_sha256. Only confirm with expected_sha256 when native simulation
is intended. Read verified data with proteus_read_waveform. FREQ uses Hz and TIME uses seconds.

8.9 SP2 native menu IDs (for the expert escape hatch proteus_menu):
  516 Save Project; 59 Netlist Compiler; 56 ASCII Data Import Tool;
  560 Run Simulation (also resume); 565 Pause; 566 Stop. Menu 567 does not verify advancement.
Preview proteus_step only on calibrated 555, Counter or AT89C51 projects. Confirmation
starts a fresh copy, checks up to three steps, restores the settings and closes the copy.

File access through tools is confined to the configured workspace/allowed roots. Proteus 8.9 SP2
saves projects as ZIP FILEVER 821 / RELEASE 809 and writes logical SDF text with a .TXT suffix.
"""


def _annotations(*, read_only: bool, destructive: bool = False, idempotent: bool = False) -> ToolAnnotations:
    return ToolAnnotations(
        read_only_hint=read_only,
        destructive_hint=destructive,
        idempotent_hint=idempotent,
        open_world_hint=False,
    )


def create_server(settings: Settings | None = None, controller: Controller | None = None) -> MCPServer:
    """Build an isolated MCP server (used by the CLI and tests)."""
    settings = settings or Settings.from_env()
    controller = controller or Controller(settings)
    coordinator = Coordinator(controller)
    server_type = MCPServer
    if settings.device_library is not None:
        from .device_tools import DeviceQueryServer, register

        server_type = DeviceQueryServer
    mcp = server_type(
        "proteus89",
        title="Proteus 8.9 SP2 MCP",
        description="Unofficial Windows automation, SDF netlist and simulation control for Proteus 8.9 SP2.",
        instructions=INSTRUCTIONS,
        version=__version__,
    )

    def _log_failure(exc: BaseException) -> str | None:
        try:
            log_dir = settings.ensure_artifact_dir("logs")
            log_path = log_dir / f"error_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.log"
            log_path.write_text(traceback.format_exc(), encoding="utf-8")
            return str(log_path)
        except Exception:
            return None

    def _error(exc: BaseException, *, query: bool = False) -> dict[str, Any]:
        if isinstance(exc, WriterBusy):
            return dict(ok=False, error=str(exc), error_type="WriterBusy",
                        hint="Finish the active task or close/detach the owning session. Read-only replay remains available.")
        if isinstance(exc, ControllerError):
            result = {"ok": False, "error": str(exc), "error_type": type(exc).__name__, "hint": exc.hint}
            if exc.details is not None:
                result["details"] = exc.details
            return result
        if isinstance(exc, WinApiError):
            return {
                "ok": False,
                "error": str(exc),
                "error_type": type(exc).__name__,
                "hint": "Check that Proteus is visible, the desktop is unlocked, and both are in the same Windows session.",
            }
        if isinstance(exc, (ValueError, ConfigurationError, SdfFormatError, ProjectFormatError)):
            return {"ok": False, "error": str(exc), "error_type": type(exc).__name__}
        if query:
            return {"ok": False, "error": "Unable to read device data", "error_type": type(exc).__name__}
        log_path = _log_failure(exc)
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "error_type": type(exc).__name__,
            "hint": "Unexpected server error. Check the Proteus UI for a dialog and inspect the server log"
                    + (f": {log_path}" if log_path else "."),
        }

    def tool(name: str, description: str, *, read_only: bool, destructive: bool = False,
             idempotent: bool = False):
        annotations = _annotations(read_only=read_only, destructive=destructive, idempotent=idempotent)

        def decorate(fn):
            signature = inspect.signature(fn)

            @mcp.tool(name=name, description=description, annotations=annotations, structured_output=False)
            @functools.wraps(fn)
            def wrapped(*args, **kwargs):
                try:
                    params = signature.bind(*args, **kwargs).arguments
                    result = coordinator.call(name, read_only, params, lambda: fn(*args, **kwargs), _error)
                    if isinstance(result, dict):
                        return {"ok": True, **result}
                    return result
                except BaseException as exc:  # KeyboardInterrupt/SystemExit are re-raised below
                    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                        raise
                    return _error(exc, query=name in {"proteus_search_devices", "proteus_device_info"})
            return wrapped

        return decorate

    if settings.device_library is not None:
        register(tool, settings)

    @tool(
        "proteus_doctor",
        "Check Windows, Python, dependencies, the discovered PDS.EXE/version, allowed roots, desktop access, "
        "and running Proteus windows. Start here when something does not work. Read-only.",
        read_only=True, idempotent=True,
    )
    def proteus_doctor() -> dict[str, Any]:
        return diagnose(settings)

    @tool(
        "proteus_status",
        "Report server configuration, detected Proteus install/version, running PDS.EXE PIDs, and the attached "
        "target/project/simulation observation. Call before choosing open vs attach. Read-only.",
        read_only=True, idempotent=True,
    )
    def proteus_status(include_menus: bool = False) -> dict[str, Any]:
        return controller.status(include_menus=include_menus)

    @tool(
        "proteus_task_status",
        "Read a task by job_id or the last task on this server. Check task.state separately "
        "from evidence.state (workspace file hashes) and session (live revision on this server). "
        "Never retry an interrupted input without inspecting the application.",
        read_only=True, idempotent=True,
    )
    def proteus_task_status(job_id: str | None = None) -> dict[str, Any]:
        return coordinator.status(job_id)

    @tool(
        "proteus_rollback",
        "Preview offline restoration of an owned workspace project from its native save job_id. "
        "Close Proteus first. Only if the current file still matches the recorded saved bytes, "
        "confirm with expected_plan_sha256 from the preview. Keeps the displaced file.",
        read_only=False, destructive=True,
    )
    def proteus_rollback(job_id: str, project_path: str, confirm: bool = False,
                         expected_plan_sha256: str | None = None) -> dict[str, Any]:
        return checkpoints.restore(settings, coordinator.journal, job_id, project_path,
                                   confirm, expected_plan_sha256)

    @tool(
        "proteus_recover_dialog",
        "Preview cancellation of one known Netlist Compiler dialog recorded by a failed job_id "
        "in this owned session. Confirm with expected_sha256 from dialog_sha256. "
        "Unknown dialogs stay untouched. Never retries the original operation.",
        read_only=False, destructive=True,
    )
    def proteus_recover_dialog(job_id: str, confirm: bool = False,
                               expected_sha256: str | None = None) -> dict[str, Any]:
        return recovery.recover(controller, coordinator.live, coordinator.pending,
                                job_id, confirm, expected_sha256)

    @tool(
        "proteus_attach",
        "Attach to one already-running Proteus 8.9 SP2 process by PID. Omit pid only when exactly one main "
        "window exists. This never closes the user's process; proteus_close only detaches from it. Attach reads "
        "the project path from the PDS.EXE command line.",
        read_only=False, destructive=False,
    )
    def proteus_attach(pid: int | None = None) -> dict[str, Any]:
        return controller.attach(pid)

    @tool(
        "proteus_open",
        "Launch Proteus 8.9 SP2 PDS.EXE with a .pdsprj inside PROTEUS_MCP_ALLOWED_ROOTS, wait for its main "
        "window and attach to the server-owned process. Refuses if another PDS target is already running. "
        "Prefer a disposable project copy. Use proteus_close to exit the owned instance. "
        "Optional expected_job_id pins the previously generated project and its evidence.",
        read_only=False,
    )
    def proteus_open(project: str, timeout_s: float | None = None,
                     expected_job_id: str | None = None) -> dict[str, Any]:
        return controller.open_project(project, timeout_s)

    @tool(
        "proteus_close",
        "Close a server-owned Proteus process (they may prompt about unsaved changes), or detach from an "
        "attached user process without closing it. save_first saves before closing. discard_unsaved answers No "
        "to an unsaved-changes prompt (use carefully). force terminates only a server-owned process.",
        read_only=False, destructive=True,
    )
    def proteus_close(discard_unsaved: bool = False, save_first: bool = False,
                      force: bool = False) -> dict[str, Any]:
        return controller.close(discard_unsaved=discard_unsaved, save_first=save_first, force=force)

    @tool(
        "proteus_inspect",
        "Inspect the target: top-level windows including Proteus Qt dialogs (New Project wizard, Pick Devices) "
        "and native #32770 dialogs, visible controls with window IDs/rects, current simulation observation, and "
        "optionally native menus. Defaults are concise (menus off, main toolbar widgets off, dialog controls "
        "on). compact=true omits controls/details; include_widgets=true adds main-window toolbar children; "
        "include_menus=true adds native menu commands. Read-only.",
        read_only=True, idempotent=True,
    )
    def proteus_inspect(include_menus: bool = False, compact: bool = False,
                        include_controls: bool = True, include_widgets: bool = False) -> dict[str, Any]:
        return controller.inspect(include_menus=include_menus, compact=compact,
                                  include_controls=include_controls, include_widgets=include_widgets)

    @tool(
        "proteus_screenshot",
        "Capture a target window with PrintWindow (no OCR/accessibility needed) and return a PNG plus a "
        "single-use snapshot_id. scope='main' is the project window; 'dialog' is the top enabled target dialog "
        "(native #32770 OR Qt window such as Pick Devices / New Project wizard); 'active' is the real "
        "foreground target window, else an enabled dialog, else main. All geometry is physical-pixel DPI-aware; "
        "metadata includes window_rect, DWM visible-frame bounds, DPI and coordinate_mapping. Coordinates for "
        "proteus_hover/proteus_click are pixels in this image. Optional save_to is a new .png inside allowed roots.",
        read_only=True,
    )
    def proteus_screenshot(scope: Literal["main", "dialog", "active"] = "main",
                           save_to: str | None = None) -> list[Any]:
        meta, image_path = controller.screenshot(scope, save_to)
        return [meta, Image(path=str(image_path), format="png")]

    @tool(
        "proteus_click",
        "Send one real physical mouse click (left/right, count 1 or 2) to a pixel in a fresh proteus_screenshot "
        "image. The pointer is moved and dwells dwell_ms (default 120) before the click so Qt/Proteus sees a real "
        "hover first. Requires an unused, unexpired snapshot_id; rejected if the window moved/resized, is "
        "disabled/hidden/covered or no longer foreground. Optional modifiers: ctrl, alt, shift, win. In a "
        "DEVICES-list placement flow, a click can only arm the magenta preview; take a new screenshot and click "
        "again to commit, then verify with a new screenshot/netlist. dispatched=true is not placement proof.",
        read_only=False, destructive=True,
    )
    def proteus_click(snapshot_id: str, x: int, y: int,
                      button: Literal["left", "right"] = "left",
                      count: Literal[1, 2] = 1,
                      modifiers: list[str] | None = None, dwell_ms: int = 120) -> dict[str, Any]:
        return controller.click(snapshot_id, x, y, button=button, count=count, modifiers=modifiers,
                                dwell_ms=dwell_ms)

    @tool(
        "proteus_hover",
        "Move the REAL physical pointer to a pixel in a fresh proteus_screenshot image and wait settle_ms "
        "(0–2000, default 250) without clicking, then leave it there. Use to position a Qt tooltip, "
        "wire/component ghost, or placement preview before taking a new screenshot and choosing a click. "
        "Requires and consumes an unused snapshot_id; same window/rect/visible/enabled/coverage checks as "
        "proteus_click apply. A new screenshot is required before the next input.",
        read_only=False, destructive=True,
    )
    def proteus_hover(snapshot_id: str, x: int, y: int, settle_ms: int = 250) -> dict[str, Any]:
        return controller.hover(snapshot_id, x, y, settle_ms=settle_ms)

    @tool(
        "proteus_keys",
        "Send a keyboard shortcut such as 'Escape', 'F6', 'p', 'ctrl+s' or 'shift+F10' to the window captured "
        "by a fresh proteus_screenshot token. It is made foreground first; the token is single-use. After the "
        "call take a new screenshot. Keyboard shortcuts can change modes or invoke destructive commands.",
        read_only=False, destructive=True,
    )
    def proteus_keys(snapshot_id: str, key: str, modifiers: list[str] | None = None) -> dict[str, Any]:
        return controller.keys(snapshot_id, key, modifiers=modifiers)

    @tool(
        "proteus_type",
        "Type literal Unicode text into the currently focused edit control of the window captured by a fresh "
        "proteus_screenshot token. Up to 4000 characters; newline and tab become Enter and Tab. First click "
        "the target edit field and take a new screenshot. The token is single-use. If Qt path fields mangle "
        "fast typing (inline completion), pass via_clipboard=true to atomically paste instead (this replaces "
        "the clipboard text).",
        read_only=False, destructive=True,
    )
    def proteus_type(snapshot_id: str, text: str, via_clipboard: bool = False) -> dict[str, Any]:
        return controller.type_text(snapshot_id, text, via_clipboard=via_clipboard)

    @tool(
        "proteus_menu",
        "Expert escape hatch: post one enabled native Proteus menu command by numeric command ID and report "
        "resulting windows/dialogs. Use proteus_inspect to discover IDs on 8.9 SP2. Common IDs: 516 save, "
        "59 netlist compiler, 56 ASCII data import, 560 run, 565 pause, 566 stop. Never auto-dismisses dialogs. "
        "When a command closes the target window (for example 315 exit), returns ok=true with target_closed=true.",
        read_only=False, destructive=True,
    )
    def proteus_menu(command_id: int, wait_seconds: float = 0.5) -> dict[str, Any]:
        return controller.menu(command_id, wait_seconds=wait_seconds)

    @tool(
        "proteus_save",
        "Save the current verified project (Ctrl+same native Save command) and automatically accept only the "
        "8.9 SP2 'File will be saved in version 8.xx format' warning. Other dialogs are left open. Validates "
        "the resulting ZIP/project and returns hashes and format metadata. Requires the attached project to "
        "be verified and inside allowed roots. Optional expected_job_id pins a live revision.",
        read_only=False, destructive=True,
    )
    def proteus_save(expected_job_id: str | None = None) -> dict[str, Any]:
        return controller.save()

    @tool(
        "proteus_export_netlist",
        "Ask native Tool → Netlist Compiler for Logical + Whole Design + Expand + SDF, save through the 8.9 "
        "NETLIST viewer's Save As dialog, close that viewer, parse the native text and return parts/nets. "
        "output is optional and must be unused inside allowed roots; 8.9 writes a .TXT suffix (this tool "
        "normalizes it). Stops with an error while simulation is active. Uses a unique artifact path by default.",
        read_only=False, destructive=False,
    )
    def proteus_export_netlist(output: str | None = None, include_details: bool = True) -> dict[str, Any]:
        return controller.export_netlist(output, include_details=include_details)

    @tool(
        "proteus_set_properties",
        "Apply ASCII Data Import updates to top-level leaf components, with a baseline native SDF identity "
        "guard. updates is ref → property map, e.g. {\"R1\":{\"VALUE\":\"7k5\"}}. The target must exist in "
        "the baseline SDF PARTLIST. ADI expressions are evaluated on hierarchical sub-sheets too (for "
        "example REF=\"R1\" also matches local R1 inside NE555 models), so the guard adds DEVICE and, when "
        "safe, baseline VALUE/PACKAGE. With verify=true (default) the tool exports the entire SDF before "
        "and after and sets verified=true ONLY if the requested target fields match and every other part, "
        "property, net, document property and modeldef is unchanged. Unexpected changes trigger one native "
        "Undo and a tool error with details. verify=false skips that diff and gives NO isolation guarantee. "
        "Values must be printable ASCII without double quotes/line breaks; REF/DEVICE changes are rejected. "
        "Leaves the project unsaved. Optional expected_job_id pins a live revision. Call proteus_save afterwards.",
        read_only=False,
    )
    def proteus_set_properties(updates: dict[str, dict[str, str]], verify: bool = True,
                               expected_job_id: str | None = None) -> dict[str, Any]:
        return controller.set_properties(updates, verify=verify)

    @tool(
        "proteus_simulation",
        "Control the interactive simulation: status, start, pause, resume, or stop. Wait_seconds (0–30) waits "
        "after transition confirmation. State uses the animation pane and a Debug-menu heuristic. "
        "simulation_time_s is displayed time or null when unverified. running_or_paused means "
        "the menu alone cannot distinguish the two. On failure query status before retrying. "
        "Blocking dialogs are left untouched.",
        read_only=False,
    )
    def proteus_simulation(action: Literal["status", "start", "pause", "resume", "stop"],
                           wait_seconds: float = 0.0) -> dict[str, Any]:
        return controller.simulation(action, wait_seconds=wait_seconds)

    @tool(
        "proteus_read_netlist",
        "Parse a previously exported Proteus 8.9 logical SDF text file inside allowed roots. Returns counts, "
        "parts, nets, endpoint rows and SHA-256. Works offline without a running Proteus. Read-only.",
        read_only=True, idempotent=True,
    )
    def proteus_read_netlist(netlist_path: str, include_details: bool = True) -> dict[str, Any]:
        return controller.read_netlist(netlist_path, include_details=include_details)

    @tool(
        "proteus_project_info",
        "Inspect a .pdsprj ZIP container without extracting it: members, PROJECT.XML timestamp attributes, "
        "ROOT.DSN/CDB sizes, archive CRC result, SHA-256 and whether it is 8.9 SP2's FILEVER 821/RELEASE 809. "
        "Read-only; path must be inside allowed roots.",
        read_only=True, idempotent=True,
    )
    def proteus_project_info(project_path: str) -> dict[str, Any]:
        return controller.project_info(project_path)

    @tool(
        "proteus_list_graphs",
        "List measured TIME/FREQ graphs, expressions, cache counts and instance parameters. Graph and channel numbers start at 1.",
        read_only=True,
        idempotent=True,
    )
    def proteus_list_graphs(project_path: str) -> dict[str, Any]:
        return capture.inventory(settings, project_path)

    @tool(
        "proteus_read_graph_cache",
        "Read one stored curve without opening Proteus. Cache can be stale or extend beyond the visible range. Numbers start at 1, offset at 0, limit 1..500.",
        read_only=True,
        idempotent=True,
    )
    def proteus_read_graph_cache(
        project_path: str,
        graph: int = 1,
        channel: int = 1,
        offset: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        return capture.cached(settings, project_path, graph, channel, offset, limit)

    @tool(
        "proteus_validate_hex",
        "Read an Intel HEX under allowed roots. Check AT89C51 (4 KiB) or AT89C52 (8 KiB) addresses, checksum, overlaps, reset entry and EOF. Returns file SHA-256 and range metadata. Does not execute or compile firmware.",
        read_only=True, idempotent=True,
    )
    def proteus_validate_hex(
        hex_path: str, device: Literal["AT89C51", "AT89C52"] = "AT89C51"
    ) -> dict[str, Any]:
        return mcu.inspect_hex(settings, hex_path, device)

    @tool(
        "proteus_replace_firmware",
        "Preview a new copy with a replacement trusted HEX for one AT89C51/52 in a flat single-sheet project. Requires long PROGRAM properties and no graph caches. Review detached_studio_members. Only the hash-pinned ERM19264 and two-digit countdown copies can exclude their embedded Studio projects. Other embedded projects are rejected. Confirm with the preview project_sha256 as expected_sha256. Does not simulate or change the source.",
        read_only=False,
    )
    def proteus_replace_firmware(
        project_path: str,
        hex_path: str,
        reference: str = "U1",
        confirm: bool = False,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        return design.swap(settings, project_path, hex_path, reference, confirm, expected_sha256)

    @tool(
        "proteus_step",
        "Preview a fresh isolated STEP sequence for pinned 555, Counter or 12 MHz AT89C51 "
        "projects only. Use 100 or 1000 microseconds and 1-3 steps. Close all Proteus sessions before confirming with "
        "expected_plan_sha256 from the preview. Runs native simulation on a copy, checks "
        "paused display times, restores settings and closes. Never auto-retry or chain calls.",
        read_only=False,
    )
    def proteus_step(
        project_path: str, duration_us: Literal[100, 1000] = 1000,
        steps: Annotated[int, Field(strict=True, ge=1, le=3)] = 1,
        confirm: StrictBool = False, expected_plan_sha256: str | None = None,
    ) -> dict[str, Any]:
        return stepping.run(settings, project_path, duration_us, steps, confirm, expected_plan_sha256)

    @tool(
        "proteus_validate_circuit",
        "Compare an on-disk workspace project against an expected whole-design SDF. Optional "
        "actual_sdf must match the candidate. Reports missing, extra and changed pins, nets, "
        "values and repair suggestions. Records a task. No ERC, simulation or edits.",
        read_only=False,
    )
    def proteus_validate_circuit(
        project_path: str, expected_sdf: str, actual_sdf: str | None = None,
        expected_job_id: str | None = None,
    ) -> dict[str, Any]:
        return circuit_review.verify(settings, project_path, expected_sdf, actual_sdf)

    @tool(
        "proteus_verify_rc",
        "Verify the 1000 ohm, 10000 nF, 5 V RC generated by expected_job_id against pinned "
        "native SDF, dual native TIME captures and save/reopen evidence. Records a task. "
        "Never launches Proteus. Use its job_id and directory for read_waveform.",
        read_only=False,
    )
    def proteus_verify_rc(project_path: str, expected_job_id: str) -> dict[str, Any]:
        return rc_review.verify(settings, project_path, coordinator.journal.read(expected_job_id))

    @tool(
        "proteus_verify_reopened_chaser",
        "On an owned clean reopened 12 MHz generated chaser, export new SDF, ERC, TIME "
        "and screenshot into the design directory. Runs native simulation. Requires the "
        "new open job as expected_job_id and the previous confirmed save as save_job_id.",
        read_only=False,
    )
    def proteus_verify_reopened_chaser(expected_job_id: str, save_job_id: str) -> dict[str, Any]:
        journal = coordinator.journal
        return reopened.run(controller, journal, journal.read(expected_job_id), journal.read(save_job_id))

    @tool(
        "proteus_verify_chaser",
        "Verify a generated default AT89C51 LED board (12 or 6 MHz) against byte-matched "
        "local native SDF, ERC, dual captures and saved/reopened evidence. Requires the "
        "proteus_generate_circuit job_id as expected_job_id. Records a verification task. "
        "Optional p2_check adds assertions to the built-in active-low sequence and timing. "
        "Never launches Proteus or changes a project. Use returned job_id for read_waveform.",
        read_only=False,
    )
    def proteus_verify_chaser(
        project_path: str, expected_job_id: str, p2_check: P2Check | None = None,
    ) -> dict[str, Any]:
        parent = coordinator.journal.read(expected_job_id)
        return chaser_review.verify(settings, project_path, parent, p2_check)

    @tool(
        "proteus_capture_waveform",
        "Optional expected_job_id pins a drawing task's output and evidence. "
        "Preview a 1-based graph by default. Only for trusted projects. confirm=true and expected_sha256 from preview run native models on fresh copies twice in an idle desktop. Requires free Proteus. Source stays unchanged. For a complete P2 graph use p2_check with sequence from t=0, samples (ms/value/mask), min_changes or restart. verified confirms capture integrity. Inspect p2.status separately. For ports=true, pass port_checks keyed by P0..P3 and inspect ports.",
        read_only=False,
    )
    def proteus_capture_waveform(
        project_path: str,
        graph: int = 1,
        confirm: bool = False,
        expected_sha256: str | None = None,
        p2_check: P2Check | None = None,
        port_checks: dict[str, P2Check] | None = None,
        expected_job_id: str | None = None,
    ) -> dict[str, Any]:
        return capture.capture(
            controller, project_path, graph, confirm, expected_sha256, p2_check, port_checks
        )

    @tool(
        "proteus_read_waveform",
        "Optional expected_job_id requires a matching, current capture or RC/chaser verification task. "
        "Recheck a capture directory and read native Graph Data rows. Optional channel is 1-based, offset 0-based, limit 1..500. Coordinates x are seconds or Hz as indicated. An optional p2_check re-evaluates the entire record, independent of page and channel.",
        read_only=True,
        idempotent=True,
    )
    def proteus_read_waveform(
        directory: str, offset: int = 0, limit: int = 100, channel: int | None = None,
        p2_check: P2Check | None = None,
        port_checks: dict[str, P2Check] | None = None,
        expected_job_id: str | None = None,
    ) -> dict[str, Any]:
        return capture.replay(settings, directory, offset, limit, channel, p2_check, port_checks)

    @tool(
        "proteus_generate_circuit",
        "Build an instrumented RC, sine divider, NOT chain, NAND with buffers or MCU board (kind at89c51 or at89c52, ports=true for 32 pull-ups instead of P2 LEDs, clock_mhz 6/11.0592/12/24, optional trusted hex_path, seconds and single_reset_ms or periodic reset_half_ms 1/5/10/50/100, otherwise RST grounded) on a calibrated blank template. Kind counter rebuilds the calibrated 74LS390 layout, 10 Hz, 1 s, with five probes. Only for a deliberate negative control set swap_q1_q2=true. Offline preview by default. Pass confirm=true and the preview project_sha256 as expected_sha256 to create a new copy. Use proteus_capture_waveform separately.",
        read_only=False,
    )
    def proteus_generate_circuit(
        plan: design.RCPlan | design.DividerPlan | design.LogicPlan | design.ChaserPlan | design.CounterPlan,
        confirm: bool = False,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        return design.generate(settings, plan, confirm, expected_sha256)

    @tool(
        "proteus_append_graph_expressions",
        "Append computed columns on a NEW copy of the calibrated Rescap graph 3 only. expressions maps unique aliases to P2-P1 or (P1-P2)*P3. P1=INPUT, P2=R1(2), P3=ICAP. Preserves the original four curves, clears only this chart's sample cache. Preview first. Confirm with expected_sha256 from project_sha256, then capture graph 3 separately.",
        read_only=False,
    )
    def proteus_append_graph_expressions(
        project_path: str,
        graph: int,
        expressions: dict[str, Literal["P2-P1", "(P1-P2)*P3"]],
        confirm: bool = False,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        return design.append_expressions(
            settings, project_path, graph, expressions, confirm, expected_sha256
        )

    @tool(
        "proteus_place_probes",
        "Instrument a NEW copy using 1..8 alias-to-pin mappings, including instance paths. Supply graph (1-based) to replace its curves, append=true to retain and extend. Omit graph only for a graphless circuit. Preview first, then confirm=true with expected_sha256 from preview project_sha256.",
        read_only=False,
    )
    def proteus_place_probes(
        project_path: str,
        pins: dict[str, str],
        mode: Literal["voltage", "digital"],
        seconds: float | None = None,
        graph: int | None = None,
        append: bool = False,
        confirm: bool = False,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        return design.place(
            settings,
            project_path,
            pins,
            mode,
            seconds,
            graph,
            append,
            confirm,
            expected_sha256,
        )

    # Keep closures alive for tests/introspection.
    mcp._proteus_controller = controller  # type: ignore[attr-defined]
    mcp._proteus_settings = settings  # type: ignore[attr-defined]
    return mcp


def main() -> None:
    """Run over stdio (the default used by MCP clients)."""
    settings = Settings.from_env()
    create_server(settings).run(transport="stdio")


if __name__ == "__main__":
    main()
