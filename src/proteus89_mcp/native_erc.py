"""Invoke menu 57 on an owned 8.9 validation copy. Never use the clipboard."""

import time

from . import winapi as ui
from .erc import read_erc_file
from .project import inspect_project


def _viewers(pid):
    return [
        w
        for w in ui.list_top_windows(pid)
        if w.visible
        and w.cls == "LX_APPLN_NoDC"
        and w.title.startswith("ELECTRICAL RULES CHECK - ")
    ]


def run_erc(controller, project, *, snapshot=False):
    with controller._lock:
        target = controller._assert_write_access()
        controller._require_unblocked_main()
        if (
            not target.owned
            or not target.project_verified
            or target.project_path != project
        ):
            raise RuntimeError("ERC requires an owned and verified validation copy")
        out = controller.settings.resolve(project.parent / "report.txt")
        if out.exists() or out.parent != project.parent:
            raise FileExistsError(out)
        if controller.simulation_status()["state"] not in {"ready", "idle"} or _viewers(
            target.pid
        ):
            raise RuntimeError("ERC requires an idle project and no prior viewer")
        entries = ui.find_menu_command(target.hwnd, 57)
        if (len(entries) != 1 or not entries[0].enabled
                or entries[0].label not in ("电气规则检测", "Electrical Rules Check")):
            raise RuntimeError("ERC command unavailable")
        previous = {w.hwnd for w in ui.list_top_windows(target.pid)}
        if not controller.menu(57, wait_seconds=1)["dispatched"]:
            raise RuntimeError("ERC was not dispatched")
        deadline = time.monotonic() + 5
        while True:
            viewers = [w for w in _viewers(target.pid) if w.hwnd not in previous]
            if viewers or time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        if len(viewers) != 1:
            raise RuntimeError("missing or ambiguous ERC viewer")
        window = viewers[0].hwnd
        try:
            if snapshot:
                with out.with_suffix(".png").open("xb") as stream:
                    ui.capture_window(window).save(stream, format="PNG")
            button = ui.find_child_button(window, 144)
            if not button:
                raise RuntimeError("missing ERC Save As")
            ui.click_window_message(button)
            dialog = controller._wait_new_dialog(
                timeout=5,
                exclude=previous,
                predicate=lambda w: (
                    w.title == "Electrical Rules Check"
                    and ui.find_file_dialog_edit(w.hwnd)
                ),
            )
            if not dialog or out.exists():
                raise RuntimeError("missing ERC file dialog or target already exists")
            controller._fill_file_dialog(dialog.hwnd, out)
            if not controller._wait_dialog_gone(dialog.hwnd):
                raise RuntimeError("ERC save dialog remained open")
            time.sleep(0.3)
            title = inspect_project(project)["title"]
            return dict(
                read_erc_file(out, project=project, design_title=title),
                executed=True,
                command_id=57,
            )
        finally:
            if not controller._close_netlist_window(window):
                raise RuntimeError("could not close ERC viewer")
