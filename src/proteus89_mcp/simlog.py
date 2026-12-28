"""Capture a known graph failure from the verified disposable PDS session."""

import json
import re
from pathlib import PureWindowsPath

from . import winapi as ui
from .controller import ControllerError
from .sdf import read_sdf_file


def _messages(hwnd):
    """Read a standard ListView's MSAA names, without focus or the clipboard."""
    import ctypes
    import uuid

    import pythoncom
    import win32gui
    from win32com.client import VARIANT

    # MSAA child count also includes the header. LVM_GETITEMCOUNT excludes it.
    count = win32gui.SendMessageTimeout(hwnd, 0x1004, 0, 0, 2, 1000)[1]
    if not 1 <= count <= 4096:
        raise ValueError("invalid log size")
    pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
    try:
        ptr = ctypes.c_void_p()
        iid = uuid.UUID(str(pythoncom.IID_IDispatch)).bytes_le
        ctypes.OleDLL("oleacc").AccessibleObjectFromWindow(
            ctypes.c_void_p(hwnd), -4, iid, ctypes.byref(ptr)
        )
        if not ptr.value:
            raise RuntimeError("missing accessible log object")
        try:
            obj = pythoncom.ObjectFromAddress(ptr.value, pythoncom.IID_IDispatch)
        finally:
            # ObjectFromAddress holds a reference. Release the original
            # IDispatch pointer using the IUnknown::Release slot.
            vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))
            ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[0][2])(ptr)

        def prop(key, *args):
            return obj.Invoke(
                obj.GetIDsOfNames(key), 0, pythoncom.DISPATCH_PROPERTYGET, True, *args
            )

        if prop("accChildCount") not in (count, count + 1):
            raise ValueError("invalid log size")
        return [
            prop("accName", VARIANT(pythoncom.VT_I4, i)) for i in range(1, count + 1)
        ]
    finally:
        obj = None
        pythoncom.CoUninitialize()


def _prompt(dialog, controls):
    if dialog.cls != "#32770" or dialog.title not in ("Vsm调试器", "原理图绘制"):
        return None
    messages = [
        " ".join(c.text.split()) for c in controls if c.cls == "Static" and c.cid == 512
    ]
    buttons = {c.cid: c for c in controls if c.cls == "Button" and c.enabled}
    if (
        dialog.title == "原理图绘制"
        and messages
        == [
            "是否希望观看仿真日志? 由Proteus生成的仿真日志包括了仿真进程和警告信息可以帮你解决潜在的问题"
        ]
        and set(buttons) == {208, 209}
        and buttons[208].text == "确定(&O)"
        and buttons[209].text == "取消(&C)"
    ):
        return buttons[208].hwnd
    if (
        dialog.title == "Vsm调试器"
        and messages
        == ["Fatal simulation error(s) encountered View the simulation log?"]
        and set(buttons) == {208, 209}
        and buttons[208].text == "是(&Y)"
        and buttons[209].text == "否(&N)"
    ):
        return buttons[208].hwnd


_EXTERNAL_MODEL = re.compile(
    r"""External model DLL ["']([^"'\r\n]{1,260}\.dll)["'] not found\."""
    r"(?:\s*GLE=(0x[0-9A-F]{1,8})\.)?",
    re.I,
)


def _model_details(message, sdf):
    """Match the reported name against saved SDF properties without loading a DLL."""
    match = _EXTERNAL_MODEL.search(message)
    if not match:
        return {}
    name = PureWindowsPath(match[1])
    result = {"model": match[1], "gle": match[2]}
    if sdf is not None:
        references = []
        for ref, part in sdf.parts.items():
            value = part.properties.get("MODDLL")
            if not value:
                continue
            candidate = PureWindowsPath(value)
            if candidate == name or (
                len(name.parts) == 1
                and candidate.name.casefold() == name.name.casefold()
            ):
                references.append(ref)
        result.update(
            references=sorted(references)[:32], reference_count=len(references)
        )
    return result


def diagnose(messages, sdf=None):
    """Report native evidence in log order. Avoid mistaking success banners for errors."""
    rules = [
        (
            "hex_open_failed",
            r"unable to open hex file|cannot open (?:the )?(?:hex|program) file",
            "Check the file name, location and permissions in the simulation copy.",
        ),
        (
            "hex_invalid",
            r"(?:invalid|checksum|format error|bad record).*(?:hex|record)|hex.*(?:invalid|checksum|format error)",
            "Check Intel HEX checksums, record format and target ROM size.",
        ),
        (
            "no_program",
            r"no program code loaded|no program file specified",
            "Check PROGRAM and any preceding loader diagnostics.",
        ),
        (
            "model_missing",
            r"no model specified|failed to load (?:model|dll)|model .*not found|could not load .*dll",
            "Check the model assignment and installed simulator libraries.",
        ),
        (
            "convergence",
            r"time ?step too small|failed to converge|convergence (?:failure|error)|singular matrix",
            "Inspect floating nodes, initial conditions and the named analog devices.",
        ),
        (
            "start_failed",
            r"simulation failed to start",
            "Inspect the preceding model and netlist messages.",
        ),
        (
            "native_fatal",
            r"fatal simulat(?:or|ion) error",
            "Inspect the complete simulation log.",
        ),
    ]
    found = []
    for n, message in enumerate(messages, 1):
        for code, pattern, hint in rules:
            if re.search(pattern, message, re.IGNORECASE):
                extra = _model_details(message, sdf) if code == "model_missing" else {}
                if extra:
                    refs = ", ".join(extra.get("references", []))
                    hint = f"Check MODDLL for {refs}. " if refs else "Check MODDLL. "
                    hint += f"Verify that {extra['model']} and its dependencies are installed for Proteus 8.9."
                found.append(
                    dict(code=code, line=n, message=message[:512], hint=hint, **extra)
                )
                break
    primary = next(
        (
            item
            for item in found
            if item["code"] not in ("no_program", "start_failed", "native_fatal")
        ),
        next(
            (item for item in found if item["code"] == "no_program"),
            found[0] if found else None,
        ),
    )
    visible = found[:16]
    if primary and primary not in visible:
        visible[-1] = primary
    return dict(
        code=primary["code"] if primary else "unclassified_failure",
        primary_line=primary["line"] if primary else None,
        hint=primary["hint"] if primary else "Review the original simulator messages.",
        findings=visible,
        total_findings=len(found),
    )


def check_failure(con, target, job, previous):
    dialogs = [w for w in ui.list_dialogs(target.pid) if w.enabled]
    if len(dialogs) != 1 or dialogs[0].hwnd in previous:
        return
    w = dialogs[0]
    button = _prompt(w, ui.list_controls(w.hwnd, visible_only=True))
    if not button:
        return
    if (
        con.target is not target
        or not target.owned
        or not target.project_verified
        or target.project_path != job / "Circuit.pdsprj"
        or ui.find_child_button(w.hwnd, 208) != button
    ):
        raise RuntimeError("unverified simulation dialog")
    warning = w.title == "原理图绘制"
    tab = "Simulation Log" if warning else "SIMULATION ERROR LOG"
    ui.click_window_message(button)
    if not ui.wait_until(
        lambda: ui.get_window_text(target.hwnd).endswith(" - " + tab), 4
    ):
        raise RuntimeError("simulation failed, no error log tab")
    con._require_unblocked_main()
    logs = [
        c
        for c in ui.list_controls(target.hwnd, visible_only=True)
        if c.text == "Log Window" and c.cls == "LX_APPLN_DClkNoDC"
    ]
    if len(logs) != 1:
        raise RuntimeError("simulation failed, no unique log window")
    viewer = ui.find_descendant(logs[0].hwnd, cls="SysListView32", cid=1, visible=True)
    if not viewer:
        raise RuntimeError("simulation failed, log unavailable")
    messages = _messages(viewer)
    try:
        sdf = read_sdf_file(job / "native.SDF")
    except (OSError, ValueError):
        # Missing optional context must not prevent preservation of native messages.
        sdf = None
    diagnosis = diagnose(messages, sdf)
    diagnosis["tab"] = tab
    if warning and not diagnosis["findings"]:
        diagnosis["code"] = "unclassified_warning"
    path = job / "simulation.json"
    with path.open("x", encoding="utf8") as f:
        json.dump(
            {"messages": messages, "diagnosis": diagnosis},
            f,
            ensure_ascii=False,
            indent=2,
        )
    raise ControllerError(
        (
            "Native simulation requires review. "
            if warning
            else "Native simulation failed. "
        )
        + " ".join(messages[-4:])[:700],
        hint=diagnosis["hint"],
        details={
            "simulation_log": str(path),
            "diagnosis": diagnosis,
            "messages": [m[:512] for m in messages[-8:]],
        },
    )
