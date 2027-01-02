"""Single owned empty-copy trial. No retries or fallback writing on uncertain state."""

from __future__ import annotations

import time
from pathlib import Path

import win32api
import win32con
from PIL import Image, ImageChops

from . import winapi
from .picker import (
    canvas_state,
    moving_preview,
    package_matches,
    palette_selected,
    picker_row,
    require,
    verify_selection,
)
from .project import sha256_file


def _access_probe(path):
    """Request an existing handle, never change contents, attributes or ACLs."""
    import winreg

    import win32file

    try:
        if path is None:
            key = (
                r"Software\Labcenter Electronics\Proteus 8 Professional"
                r"\ISIS\Symbol Library\Order"
            )
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                key,
                0,
                winreg.KEY_READ | winreg.KEY_WRITE | winreg.KEY_WOW64_32KEY,
            ):
                return 0
        directory = path.is_dir()
        handle = win32file.CreateFile(
            str(path),
            0x0002
            if directory
            else win32file.GENERIC_READ | win32file.GENERIC_WRITE,  # FILE_ADD_FILE
            win32file.FILE_SHARE_READ
            | win32file.FILE_SHARE_WRITE
            | win32file.FILE_SHARE_DELETE,
            None,
            win32file.OPEN_EXISTING,
            win32file.FILE_FLAG_BACKUP_SEMANTICS if directory else 0,
            None,
        )
        handle.Close()
        return 0
    except (OSError, win32api.error) as exc:
        return exc.winerror or -1


def library_order_access(device="BIPOLAR"):
    """Inspect the 32-bit ISIS view without creating keys or setting values."""
    import winreg

    root = r"Software\Labcenter Electronics\Proteus 8 Professional\ISIS"
    results = {}
    for kind, expected in (("Symbol", "SYSTEM"), ("Device", device)):
        path = root + "\\" + kind + r" Library\Order"
        row = {"listed": False}
        for field, mask in (
            ("query", winreg.KEY_QUERY_VALUE),
            ("set", winreg.KEY_SET_VALUE),
        ):
            try:
                with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER, path, 0, mask | winreg.KEY_WOW64_32KEY
                ) as key:
                    if field == "query":
                        count = winreg.QueryInfoKey(key)[1]
                        names = [winreg.EnumValue(key, i)[1] for i in range(count)]
                        row["listed"] = (
                            sum(str(v).upper() == expected for v in names) == 1
                        )
                    row[field] = 0
            except OSError as exc:
                row[field] = exc.winerror or -1
        results[expected] = row
    return results


def startup_check(plan):
    """Identify the observed failing environment, without requiring writable libraries in general."""
    library = Path(plan["library"])
    access = {
        name: _access_probe(library.with_name(name))
        for name in (
            "SYSTEM.LIB",
            "SYSTEM.IDX",
            library.name,
            library.with_suffix(".IDX").name,
        )
    }
    access["symbol_order"] = _access_probe(None)
    directory = _access_probe(library.parent)
    order = library_order_access(library.stem.upper())
    blocked = all(code == 5 for code in access.values())
    return {
        "ready": not blocked
        and not directory
        and all(row["listed"] for row in order.values())
        and all(code in (0, 5) for code in access.values()),
        "directory_add_file_winerror": directory,
        "order_32": order,
        "existing_rw_handle_winerror": access,
        "known_failure": "$MKRORIGIN" if blocked else None,
    }


def _dialog(window):
    return (
        window.cls == "QWidget"
        and window.title in ("Pick Devices", "选择元件", "拾取元件")
        and [
            c
            for c in winapi.list_controls(window.hwnd, visible_only=True)
            if c.text == "keywordsEdit" and c.enabled
        ]
    )


def _owned(con, project):
    target = con._assert_write_access()
    require(
        target.owned and target.project_path == project,
        "unexpected project or non-owned target",
    )
    return target


def _frame(con, folder, name, dialog=None):
    target = _owned(con, folder / "Circuit.pdsprj")
    if not dialog:
        con._require_unblocked_main()
    meta, path = con.screenshot(
        "active" if dialog else "main", str(folder / (name + ".png"))
    )
    require(
        meta["pid"] == target.pid
        and meta["hwnd"] == (dialog.hwnd if dialog else target.hwnd)
        and meta["dpi"]["window_dpi"] == 120,
        "snapshot outside expected window",
    )
    with Image.open(path) as im:
        return meta["snapshot_id"], im.convert("RGB")


def _open(con, project):
    result = con.open_project(str(project), child_temp=project.parent / "tmp")
    require(
        result["owned"]
        and result["project_verified"]
        and not result["dialogs"]
        and Path(result["project_path"]) == project,
        "unverified copy or modal on open",
    )
    con._require_unblocked_main()
    # Same Chinese Debug menu marker as STEP. A blank design may disable it.
    begin = winapi.find_menu_command(result["hwnd"], 563)
    require(
        len(begin) == 1 and begin[0].label == "开始仿真",
        "expected the validated Chinese Proteus menu",
    )
    return result["pid"]


def _close(con):
    status = con.close()
    require(status["closed"] and not status["forced"], "copy did not close normally")


def _picker_results(con, folder, dialog, before, model, library):
    """Wait only for the unchanged pre-search grid. Never repeat input."""
    require(before.size == (1343, 816), "unsupported picker geometry")
    grid = (285, 73, 1020, 794)
    initial = before.crop(grid)
    deadline = time.monotonic() + 4.0
    for attempt in range(9):
        time.sleep(0.8 if attempt == 0 else 0.25)
        token, image = _frame(con, folder, "results", dialog)
        require(image.size == before.size, "unsupported picker geometry")
        if ImageChops.difference(initial, image.crop(grid)).getbbox():
            return token, picker_row(image, model, library)
        require(
            attempt < 8 and time.monotonic() < deadline,
            "picker results did not refresh",
        )
        # Each snapshot needs a distinct name. Replay uses the final results.png.
        (folder / "results.png").rename(folder / f"waiting-{attempt + 1}.png")


def _picker_notch(con, token, dialog, *, grid=False):
    """One detent over the verified picker results or the PCB combo."""
    point = (800, 421) if grid else (1311, 748)
    con.hover(token, *point, settle_ms=100)
    xy = dialog.rect.left + point[0], dialog.rect.top + point[1]
    require(
        _dialog(dialog)
        and winapi.foreground_root() == dialog.hwnd
        and winapi.point_root_window(*xy) == dialog.hwnd
        and winapi._cursor_point() == xy,
        "picker control lost focus",
    )
    win32api.mouse_event(win32con.MOUSEEVENTF_WHEEL, 0, 0, -120, 0)
    time.sleep(0.25)


def _inset_row(con, folder, dialog, token, match, model, library):
    # The late status bar hides the last two rows. Reacquire the exact
    # pair after one scroll, then freeze that position through confirmation.
    if model not in ("RES", "CAP") or match["point"][1] < 729:
        return token, match
    (folder / "results.png").rename(folder / "edge.png")
    _picker_notch(con, token, dialog, grid=True)
    token, image = _frame(con, folder, "results", dialog)
    current = picker_row(image, model, library)
    require(
        current["point"][1] < 729
        and current["point"][0] == match["point"][0]
        and current["selected"] == match["selected"],
        "picker row did not move safely into view",
    )
    return token, current


def _select_package(con, folder, dialog, token, image, plan, point):
    steps = plan.get("package_preview_steps", [])
    if len(steps) <= 1 or package_matches(image, plan["package"]):
        return token, image
    require(
        plan["model"] == "RES" and steps[-1] == plan["package"] == "RES40",
        "unsupported package navigation",
    )
    for i, current in enumerate(steps[:-1]):
        row = verify_selection(image, "RES", "DEVICE", current)
        require(row["point"] == point, "picker shifted during package selection")
        (folder / "selected.png").rename(folder / f"package-{i}.png")
        _picker_notch(con, token, dialog)
        token, image = _frame(con, folder, "selected", dialog)
    return token, image


def _pick(con, folder, plan):
    model = plan["model"]
    library = Path(plan["library"]).stem
    token, _ = _frame(con, folder, "blank")
    con.keys(token, "p")
    dialog = con._wait_new_dialog(timeout=6)
    require(dialog is not None, "picker did not open")
    time.sleep(0.4)
    token, _ = _frame(con, folder, "picker", dialog)
    controls = _dialog(dialog)
    require(controls and len(controls) == 1, "unrecognized picker")
    rect = controls[0].rect
    con.click(
        token,
        rect.left - dialog.rect.left + rect.width // 2,
        rect.top - dialog.rect.top + rect.height // 2,
        dwell_ms=120,
    )
    token, before = _frame(con, folder, "keyword", dialog)
    con.type_text(token, model)
    token, match = _picker_results(con, folder, dialog, before, model, library)
    token, match = _inset_row(con, folder, dialog, token, match, model, library)
    if not match["selected"]:
        con.click(token, *match["point"], dwell_ms=120)
    time.sleep(0.35)
    token, im = _frame(con, folder, "selected", dialog)
    token, im = _select_package(con, folder, dialog, token, im, plan, match["point"])
    selected = verify_selection(im, model, library, plan["package"])
    require(
        match["point"] == selected["point"] and _dialog(dialog),
        "results shifted before confirmation",
    )
    # The OK button is fixed in the verified 1343 x 816 layout.
    con.click(token, 1170, 780, dwell_ms=120)
    require(con._wait_dialog_gone(dialog.hwnd), "picker did not dismiss")
    time.sleep(0.35)
    return selected


def _place(con, folder, plan, stage, *, locate=None):
    token, initial = _frame(con, folder, "palette")
    model = plan["model"]
    require(
        palette_selected(initial, model) and not canvas_state(initial),
        "palette or blank canvas not verified",
    )
    w, h = initial.size
    if locate is None:
        start = (round(w * 0.46), round(h * 0.52))
        end = (round(w * 0.58), round(h * 0.52))
    else:
        start, end = locate(initial)
    left, right = sorted([start[0], end[0]])
    region = (left - 95, start[1] - 95, right + 95, end[1] + 95)
    con.hover(token, *start, settle_ms=300)
    token, frame = _frame(con, folder, "hover")
    # Stop arming immediately on the first visible ghost. A second focus click
    # is permitted only on a still-empty, unchanged canvas with the same tool.
    for i in range(2):
        if canvas_state(frame):
            break
        require(
            palette_selected(frame, model)
            and frame.size == initial.size
            and not ImageChops.difference(
                initial.crop(region), frame.crop(region)
            ).getbbox(),
            "unexpected change before arming",
        )
        con.click(token, *start, dwell_ms=120)
        time.sleep(0.2)
        token, frame = _frame(con, folder, f"arm-{i + 1}")
    first = canvas_state(frame)
    require(first and palette_selected(frame, model), "placement preview absent")
    con.hover(token, *end, settle_ms=320)
    token, preview = _frame(con, folder, "preview")
    second = canvas_state(preview)
    moving_preview(first, second, start, end)
    require(
        preview.size == initial.size and palette_selected(preview, model),
        "palette changed during placement",
    )
    if locate is not None:
        require(locate(preview) == (start, end), "sheet moved during placement")
    require(
        sha256_file(folder / "Circuit.pdsprj") == plan["source_sha256"],
        "project changed during preview",
    )
    stage("commit_once")
    con.click(token, *end, dwell_ms=120)
    time.sleep(0.35)
    token, placed = _frame(con, folder, "committed")
    require(
        not canvas_state(placed) and placed.size == initial.size,
        "placement state uncertain",
    )
    diff = ImageChops.difference(placed.crop(region), initial.crop(region))
    box = diff.getbbox()
    require(
        box
        and (
            box[0] + region[0] > start[0] + 40
            if start[0] < end[0]
            else box[2] + region[0] < start[0] - 40
        )
        and abs((box[0] + box[2]) / 2 + region[0] - end[0]) < 70,
        "unexpected canvas delta",
    )
    con.keys(token, "esc")
    return {"start": start, "end": end, "first": first, "second": second}


def _passive_scanline(model, first, reopened):
    """Account for a single measured duplicate row at 125%, never rescale."""
    if model == "RES":
        shorter, taller = first, reopened
        size, dy, index = (56, 10), 0, 4
    elif model == "CAP":
        shorter, taller = reopened, first
        size, dy, index = (45, 22), -1, 14
    else:
        return False
    if first.size != reopened.size:
        return False
    box = shorter.getbbox()
    if not box:
        return False
    x, y, right, bottom = box
    if (right - x, bottom - y) != size or taller.getbbox() != (
        x,
        y + dy,
        right,
        bottom + dy + 1,
    ):
        return False
    a = shorter.crop(box).tobytes()
    b = taller.crop(taller.getbbox()).tobytes()
    # RES gains a row above the leads, CAP loses one below. All pixels
    # outside the duplicate four-pixel row must agree, including both leads.
    width = right - x
    end = index * width
    wall = a[end - width : end]
    return (
        wall.count(255) == 4
        and wall == a[end - 2 * width : end - width]
        and b == a[:end] + wall + a[end:]
    )


def _check_reopen(folder, model, end):
    """Compare the symbol itself, ignoring grid lines and the hover highlight."""
    x, y = end
    masks = []
    for name in ("committed", "reopened"):
        with Image.open(folder / (name + ".png")) as source:
            frame = source.convert("RGB")
        require(
            palette_selected(frame, model) and not canvas_state(frame),
            "wrong reopened state",
        )
        r, g, b = frame.crop((x - 96, y - 96, x + 96, y + 96)).split()
        masks.append(
            ImageChops.darker(
                r.point(lambda v: 255 if 110 < v < 180 else 0),
                ImageChops.lighter(g, b).point(lambda v: 255 if v < 35 else 0),
            )
        )
    a, b = masks
    total = max(m.histogram()[255] for m in masks)
    require(
        total >= 100
        and (
            ImageChops.darker(a, b).histogram()[255] >= total * 0.8
            or _passive_scanline(model, a, b)
        ),
        "reopened symbol does not match placement",
    )


def replay_capture(folder, plan, native):
    """Re-evaluate the actual selection and moving preview without desktop input."""

    def frame(name):
        with Image.open(folder / (name + ".png")) as source:
            return source.convert("RGB")

    model = plan["model"]
    library = Path(plan["library"]).stem
    selected = verify_selection(frame("selected"), model, library, plan["package"])
    if list(folder.glob("package-*.png")):
        steps = plan["package_preview_steps"][:-1]
        require(
            len(list(folder.glob("package-*.png"))) == len(steps)
            and all(
                verify_selection(frame(f"package-{i}"), model, library, label)["point"]
                == selected["point"]
                for i, label in enumerate(steps)
            ),
            "package navigation evidence changed",
        )
    require(
        selected["point"] == picker_row(frame("results"), model, library)["point"]
        and list(selected["point"]) == native["selected"]["point"]
        and list(selected["highlight"]) == native["selected"]["highlight"]
        and native["selected"]["selected"] is True,
        "recorded selection changed",
    )
    require(
        not canvas_state(frame("blank")) and palette_selected(frame("palette"), model),
        "unexpected initial state",
    )
    preview = native["preview"]
    start = next(
        (n for n in ("arm-2", "arm-1", "hover") if (folder / (n + ".png")).exists()),
        "hover",
    )
    first, second = canvas_state(frame(start)), canvas_state(frame("preview"))
    moving_preview(first, second, preview["start"], preview["end"])
    require(
        list(first) == preview["first"] and list(second) == preview["second"],
        "preview changed",
    )
    _check_reopen(folder, model, preview["end"])


def _private_temp(folder):
    temp = folder / "tmp"
    temp.mkdir()
    require(temp.resolve() == temp, "redirected private temporary directory")
    probe = temp / "probe"
    with probe.open("xb") as stream:
        stream.write(b"ok")
    require(probe.read_bytes() == b"ok", "private temporary directory unavailable")
    probe.unlink()


def calibrate(con, folder, plan, stage):
    require(win32api.GetSystemMetrics(80) == 1, "requires a single monitor")
    project = folder / "Circuit.pdsprj"
    _private_temp(folder)
    stage("open_empty_copy")
    pid = _open(con, project)
    stage("pick_exact")
    selected = _pick(con, folder, plan)
    stage("verify_preview")
    preview = _place(con, folder, plan, stage)
    stage("save")
    _owned(con, project)
    con.save()
    saved = sha256_file(project)
    require(saved != plan["source_sha256"], "no new saved contents")
    _close(con)
    stage("reopen")
    reopened = _open(con, project)
    _frame(con, folder, "reopened")
    stage("logical_sdf")
    con.export_netlist(
        str(folder / "native.sdf"), include_details=False, direct_file=True
    )
    _close(con)
    require(saved == sha256_file(project), "project changed on reopen")
    # For passives, _publish replays the frames after capture.json and the
    # complete snapshot are durable, so an offline mismatch is reviewable.
    if plan["model"] == "BC547":
        _check_reopen(folder, plan["model"], preview["end"])
    return {
        "selected": selected,
        "preview": preview,
        "saved_sha256": saved,
        "pid": pid,
        "reopened_pid": reopened,
    }


def cleanup(con, folder):
    """Cancel only the known picker and discard only our disposable copy."""
    if not con.target:
        return {"detached": True}
    try:
        target = _owned(con, folder / "Circuit.pdsprj")
        dialogs = [
            w for w in winapi.list_dialogs(target.pid) if w.enabled and w.visible
        ]
        if dialogs:
            require(
                len(dialogs) == 1 and _dialog(dialogs[0]),
                "unknown modal left untouched",
            )
            token, _ = _frame(con, folder, "cancel-picker", dialogs[0])
            con.keys(token, "esc")
            require(con._wait_dialog_gone(dialogs[0].hwnd), "picker still open")
        return con.close(discard_unsaved=True)
    except Exception as exc:  # noqa: BLE001 - cleanup must preserve the original failure
        return {"closed": False, "error": str(exc)}
