"""Guarded native animation stepping for fixed Proteus 8.9 SP2 desktop fixtures."""

import hashlib
import json
import re
import time
from decimal import Decimal

import win32gui
import win32process

from . import winapi as ui
from .graph_native import _wait_for_export
from .project import sha256_file
from .simulation import decode_pane

# SHA-256 of the RGB region in the calibrated 125% paused toolbar.
STEP_ICON = "52ec1dbcd30011c4e2eb697770c3822a97a177d8226bc5ab0ef5aa250962f7dd"


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def _write_json(path, data):
    with path.open("x", encoding="utf8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


EDITS = (513, 769, 1025, 1281, 1537, 2305, 2561)
CHECKS = (3072, 3328, 3584, 3840)
TITLE = {"动画仿真电路配置", "Animated Circuits Configuration"}
ONE_MS = Decimal("0.001")
EDIT_TEXT = re.compile(r"[0-9eE.+munµμpsS -]{1,25}")


def duration(text):
    match = re.fullmatch(
        r"(\d+(?:\.\d*)?(?:[eE][+-]?\d+)?)\s*([munµμp]?)[sS]?", text.strip()
    )
    require(match is not None, "unknown time unit: " + text)
    factor = {"": 0, "m": -3, "u": -6, "µ": -6, "μ": -6, "n": -9, "p": -12}
    return Decimal(match[1]).scaleb(factor[match[2]])


def read_fields(hwnd):
    controls = ui.list_controls(hwnd, visible_only=True)

    def control(cls, cid):
        found = [c for c in controls if c.cls == cls and c.cid == cid]
        require(len(found) == 1, f"expected unique {cls} {cid}")
        return found[0]

    target = control("Edit", 1025)
    require(target.enabled, "step time disabled")
    return dict(
        edits={str(i): control("Edit", i).text for i in EDITS},
        boxes={str(i): control("Button", i).checked for i in CHECKS},
    ), target.hwnd


def submit(edit, dialog, value):
    require(
        EDIT_TEXT.fullmatch(value) is not None,
        "unsupported edit text",
    )
    win32gui.SendMessageTimeout(dialog, 0x28, edit, 1, 3, 600)
    win32gui.SendMessageTimeout(edit, 0xB1, 0, -1, 3, 600)
    for ch in value:
        win32gui.SendMessageTimeout(edit, 0x102, ord(ch), 1, 3, 600)
    require(ui._message_text(edit).strip() == value, "edit did not accept value")
    ok = ui.find_child_button(dialog, 1)
    require(ok, "missing OK")
    win32gui.SendMessageTimeout(dialog, 0x28, ok, 1, 3, 600)
    require(
        duration(ui._message_text(edit)) == duration(value), "edit changed on commit"
    )


class Trial:
    def __init__(self, con, project, report):
        self.con = con
        self.project = project
        self.folder = project.parent
        self.report = report
        self.original = None
        self.changed = False

    def owner(self):
        t = self.con._require_target()
        require(
            t.owned
            and t.project_verified
            and t.project_path == self.project
            and t.pid == self.report["pid"]
            and t.hwnd == self.report["hwnd"],
            "lost ownership",
        )
        return t

    def _edit_time(self, fields, edit, hwnd, value):
        if fields["edits"]["1025"].strip() == value:
            return False
        submit(edit, hwnd, value)
        return True

    def options(self, label, value=None):
        t = self.owner()
        matches = [
            e
            for e in ui.list_menu_items(t.hwnd)
            if e.label.replace("(A)", "").rstrip(". ")
            in {"设置动画选项", "Set Animation Options"}
        ]
        require(
            len(matches) == 1 and matches[0].enabled,
            "animation menu missing or ambiguous",
        )
        cmd = matches[0].command_id
        require(cmd == 103, "unexpected animation command")
        existing = {w.hwnd for w in ui.list_top_windows(t.pid)}
        self.con.menu(cmd, wait_seconds=0.3)
        dlg = self.con._wait_new_dialog(timeout=3, exclude=existing)
        if dlg:
            self.report["dialog_title"] = dlg.title
        require(
            dlg
            and dlg.pid == t.pid
            and dlg.owner == t.hwnd
            and dlg.cls == "#32770"
            and dlg.title in TITLE,
            "unexpected modal dialog",
        )
        hwnd = dlg.hwnd

        def finish(cid):
            self.owner()
            current = ui.window_info(hwnd)
            require(
                current.pid == t.pid
                and current.owner == t.hwnd
                and current.title in TITLE
                and current.enabled,
                "dialog changed",
            )
            button = ui.find_child_button(hwnd, cid)
            require(
                button
                and ui.click_window_message(button)
                and self.con._wait_dialog_gone(hwnd),
                "animation dialog did not close",
            )

        try:
            fields, edit = read_fields(hwnd)
            self.report["options"][label] = fields

            if value is not None:
                require(self.original is not None, "no baseline")
                if label == "change":
                    require(
                        fields == self.original,
                        "animation settings changed before trial",
                    )
                if self._edit_time(fields, edit, hwnd, value):
                    self.changed = True
                    finish(1)
                    return fields
            finish(2)
            return fields
        except BaseException:
            if (
                ui.window_exists(hwnd)
                and ui.is_visible(hwnd)
                and ui.window_info(hwnd).enabled
            ):
                finish(2)
            raise

    def sample(self, label):
        t = self.owner()
        row = self.con.simulation("status")
        frame = ui.capture_animation_pane(t.hwnd, t.pid)
        path = self.folder / (label + ".png")
        frame.save(path)
        reading = decode_pane(frame)
        self.report["samples"].append(
            dict(label=label, sha256=sha256_file(path), observation=row)
        )
        require(
            reading
            and reading.state == row["state"] == "paused"
            and not (
                reading.timer_breakpoint or row["timer_breakpoint"] or row["blocked"]
            )
            and row["basis"] == "animation_pane"
            and reading.raw == row["time_text"]
            and reading.seconds is not None
            and reading.seconds == Decimal(str(row["simulation_time_s"]))
            and reading.resolution == Decimal(str(row["time_resolution_s"]))
            and row["time_source"] == "animation_pane",
            "pause or time not confirmed",
        )

        return reading.seconds

    def step(self, i):
        t = self.owner()
        self.con._require_unblocked_main()
        tools = [
            c
            for c in ui.list_controls(t.hwnd, visible_only=True)
            if c.cls == "ToolbarWindow32"
            and c.enabled
            and win32gui.GetDlgCtrlID(win32gui.GetParent(c.hwnd)) == 8194
            and (c.rect.width, c.rect.height) == (184, 34)
        ]
        require(len(tools) == 1, "cannot bind unique animation toolbar")
        h = tools[0].hwnd
        require(
            win32process.GetWindowThreadProcessId(h)[1] == t.pid
            and win32gui.IsChild(t.hwnd, h),
            "toolbar owner mismatch",
        )
        current = ui.capture_window(h, passive=True).convert("RGB")
        current.save(self.folder / f"toolbar{i}.png")
        require(
            current.size == (184, 34)
            and hashlib.sha256(current.crop((47, 0, 87, 34)).tobytes()).hexdigest()
            == STEP_ICON,
            "STEP button image differs from paused reference",
        )
        self.owner()
        self.con._require_unblocked_main()
        require(
            win32gui.IsChild(t.hwnd, h)
            and win32process.GetWindowThreadProcessId(h)[1] == t.pid,
            "toolbar changed before dispatch",
        )
        # Send one short press/release to the calibrated STEP button only.
        point = (16 << 16) | 66
        win32gui.PostMessage(h, 0x201, 1, point)
        win32gui.PostMessage(h, 0x202, 0, point)

    def measure(self, requested, count=3):
        """One fresh paused run. MCU startup may leave a nonzero origin."""
        self.owner()
        self.con.menu(563, wait_seconds=0.5)
        initial = prev = self.sample("begin")
        self.report["start_ns"] = int(initial.scaleb(9))
        for i in range(1, count + 1):
            self.step(i)
            time.sleep(0.35)
            stamp = self.sample(f"step{i}")
            time.sleep(0.18)
            held = self.sample(f"held{i}")
            require(stamp == held, "pause did not hold")
            delta = stamp - prev
            self.report["end_ns"] = int(stamp.scaleb(9))
            self.report["delta_s"].append(str(delta))
            require(
                delta == requested and stamp == initial + i * requested,
                f"STEP did not advance by {(requested * 1000).normalize():f} ms (observed {delta} s)",
            )
            prev = stamp
        self.report["steps_passed"] = True

    def stop(self):
        self.owner()
        if self.con.simulation_status()["state"] in (
            "paused",
            "running",
            "running_or_paused",
        ):
            stopped = self.con.simulation("stop")
            require(stopped["confirmed"], "simulation did not stop")
        _wait_for_export(self.con)

    def execute(self, requested=ONE_MS, count=3):
        self.original = self.options("before")
        original_text = self.original["edits"]["1025"].strip()
        require(EDIT_TEXT.fullmatch(original_text), "cannot restore this step setting")
        baseline = duration(original_text)
        _write_json(self.folder / "original.json", self.original)
        self.report["restored"] = False
        try:
            if baseline != requested:
                self.options(
                    "change",
                    "100u"
                    if requested == Decimal("0.0001")
                    else format(requested, "f"),
                )
            applied = self.options("applied")
            expected = json.loads(json.dumps(self.original))
            expected["edits"]["1025"] = applied["edits"]["1025"]
            require(
                duration(applied["edits"]["1025"]) == requested and expected == applied,
                "unexpected step setting (1 ms or 100 us required)",
            )
            self.measure(requested, count)
        finally:
            self.stop()
            if self.changed:
                self.options("restore", original_text)
            after = self.options("after")
            self.report["restored"] = after == self.original
            require(self.report["restored"], "original animation settings not restored")
