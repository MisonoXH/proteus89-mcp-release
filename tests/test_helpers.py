from __future__ import annotations

from pathlib import Path

import pytest

from proteus89_mcp import winapi
from proteus89_mcp.controller import Controller, _sim_state, _title_matches_project

READY = {"run": True, "run_no_break": True, "run_timed": True, "begin": True,
         "pause": True, "stop": True, "step": True}


def test_sim_state_machine_hints() -> None:
    running = {"run": False, "pause": True, "stop": True, "step": False}
    paused_hint = {"run": False, "pause": True, "stop": True, "step": False}
    resumed_flags = {"run": True, "pause": False, "stop": True, "step": True}
    stopped = {"run": True, "pause": False, "stop": False, "step": False}
    assert _sim_state(READY, None) == "ready"
    assert _sim_state(stopped, "idle") == "idle"
    assert _sim_state(running, "running") == "running"
    assert _sim_state(running, None) == "running_or_paused"
    assert _sim_state(paused_hint, "paused") == "paused"
    assert _sim_state(resumed_flags, "running") == "running"
    assert _sim_state(resumed_flags, None) == "running_or_paused"
    assert _sim_state(None, None) == "unknown"
    assert _sim_state({"run": True, "pause": False, "stop": True, "step": False}, None) == "unknown"


def test_title_project_matching() -> None:
    assert _title_matches_project("demo - Proteus 8 Professional - 原理图绘制", Path("C:/x/demo.pdsprj"))
    assert _title_matches_project("*demo - Proteus 8 Professional", Path("C:/x/demo.pdsprj"))
    assert not _title_matches_project("other - Proteus 8 Professional", Path("C:/x/demo.pdsprj"))
    assert not _title_matches_project("demo - Proteus 8 Professional", None)


def test_format_warning_regex() -> None:
    assert Controller._format_warning_match(
        "File will be saved in version 8.21 format.\nThis format cannot be loaded by older versions."
    ) == "8.21"
    assert Controller._format_warning_match("nothing to see") is None


def test_validate_updates_normalises_and_rejects_bad_input() -> None:
    controller = Controller.__new__(Controller)
    cleaned = Controller._validate_updates(controller, {"R1": {"value": "7k5"}, "C2": {"VALUE": "1u"}})
    assert cleaned == {"R1": {"VALUE": "7k5"}, "C2": {"VALUE": "1u"}}
    with pytest.raises(ValueError, match="REF/DEVICE"):
        Controller._validate_updates(controller, {"R1": {"REF": "R2"}})
    with pytest.raises(ValueError, match="printable ASCII"):
        Controller._validate_updates(controller, {"R1": {"VALUE": "坏"}})
    with pytest.raises(ValueError, match="printable ASCII"):
        Controller._validate_updates(controller, {"R1": {"VALUE": 'a"b'}})
    with pytest.raises(ValueError, match="Invalid component reference"):
        Controller._validate_updates(controller, {"R1; DROP": {"VALUE": "1"}})


def test_key_combo_parsing() -> None:
    if not winapi.IS_WINDOWS:
        pytest.skip("Win32-only key table")
    assert winapi.parse_key_combo("ctrl+shift+s") == ("s", ["ctrl", "shift"])
    assert winapi.parse_key_combo("F6") == ("f6", [])
    assert winapi.parse_key_combo("Escape", ["alt"]) == ("escape", ["alt"])
    assert winapi.key_virtual_code("F6") == (0x75, False)
    assert winapi.key_virtual_code("left") == (0x25, True)
    with pytest.raises(ValueError):
        winapi.key_virtual_code("not-a-key")
    with pytest.raises(ValueError):
        winapi.parse_key_combo("hyper+x")


def test_qt_window_classification() -> None:
    rect = winapi.Rect(0, 0, 800, 600)
    base = dict(pid=1, visible=True, enabled=True, iconic=False, has_menu=False, owner=0)
    qt = winapi.WindowInfo(hwnd=1, cls="QWidget", title="Pick Devices", rect=rect, **base)
    native = winapi.WindowInfo(hwnd=2, cls="#32770", title="Netlist Compiler", rect=rect, **base)
    main = winapi.WindowInfo(hwnd=3, cls="LX_APPLN_DClkNoDC", title="x - Proteus", rect=rect,
                             has_menu=True, **{k: v for k, v in base.items() if k != "has_menu"})
    assert winapi.is_qt_class("QWidget")
    assert winapi.is_qt_class("Qt51514QWindowIcon")
    assert winapi.window_kind(qt) == "qt_dialog"
    assert winapi.window_kind(native) == "native_dialog"
    assert winapi.window_kind(main) == "main"
    assert winapi.is_dialog_window(qt)
    assert winapi.is_dialog_window(native)
    assert not winapi.is_dialog_window(main)


def test_dpi_info_is_physical_after_awareness() -> None:
    if not winapi.IS_WINDOWS:
        pytest.skip("Win32-only DPI check")
    winapi.set_dpi_awareness()
    info = winapi.dpi_info()
    assert info["dpi_awareness_set"] is True
    assert info["awareness_requested"] in {"per-monitor-v2", "system-aware"}
    assert info["screen_width"] > 0 and info["screen_height"] > 0
