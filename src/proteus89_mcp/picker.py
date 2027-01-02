"""Offline pixel checks for the measured Proteus 8.9, 125% picker and canvas."""

from __future__ import annotations

from functools import lru_cache

import win32api
import win32gui
import win32ui
from PIL import Image, ImageChops


class Unverified(ValueError):
    """The next desktop action is not justified by the captured frame."""


def require(condition, reason):
    if not condition:
        raise Unverified(reason)


@lru_cache(maxsize=128)
def _render(text, face, height, background, light):
    """Render the complete expected cell with the host's font rasterizer."""
    handle = win32gui.GetDC(0)
    try:
        src = win32ui.CreateDCFromHandle(handle)
        dc = src.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(src, 256, 44)
        previous = dc.SelectObject(bmp)
        try:
            font = win32ui.CreateFont(
                {
                    "name": face,
                    "height": -height,
                    "weight": 400,
                    "quality": 5,
                    "charset": 1,
                }
            )
            dc.SelectObject(font)
            dc.FillSolidRect((0, 0, 256, 44), win32api.RGB(*background))
            dc.SetTextColor(0xFFFFFF if light else 0)
            dc.SetBkMode(1)
            # Measured Qt pair spacing relative to GDI on the 125% results grid.
            pairs = {"AT": -2, "LA": 1} if face == "Microsoft YaHei" else {}
            x, start = 4, 0
            for i in range(1, len(text)):
                delta = pairs.get(text[i - 1 : i + 1])
                if delta:
                    run = text[start:i]
                    dc.TextOut(x, 2, run)
                    x += dc.GetTextExtent(run)[0] + delta
                    start = i
            dc.TextOut(x, 2, text[start:])
            return Image.frombytes(
                "RGB", (256, 44), bmp.GetBitmapBits(True), "raw", "BGRX"
            )
        finally:
            dc.SelectObject(previous)
            dc.DeleteDC()
            win32gui.DeleteObject(bmp.GetHandle())
    finally:
        win32gui.ReleaseDC(0, handle)


def _ink(image, background, light):
    band = image.getchannel("R") if light else image.convert("L")
    value = background[0] if light else sum(background) // 3
    threshold = (255 - value if light else value) * 0.35
    mask = band.point(
        lambda x: 255 if (x - value if light else value - x) > threshold else 0
    )
    box = mask.getbbox()
    return mask.crop(box) if box else None


def _reference_tones(rendered, cell, background, light):
    """Match measured GDI coverage ramps without changing the screenshot."""
    if not light and background == (240, 240, 240):
        linear = (0, 40, 80, 120, 160, 200, 240)
        archived = (0, 54, 96, 135, 171, 206, 240)
    elif (not light and background == (255, 255, 255)) or (
        light and background in {(0, 120, 212), (0, 120, 215)}
    ):
        linear = (0, 43, 85, 128, 170, 212, 255)
        archived = (0, 58, 102, 144, 182, 219, 255)
    else:
        return rendered

    # _ink uses red alone for white labels and all channels for dark text.
    channels = ("R",) if light else ("R", "G", "B")

    def ramp(image, channel):
        colors = image.getchannel(channel).getcolors(7)
        return tuple(sorted(value for _, value in colors)) if colors else ()

    # Either host may have made the capture. Require the complete, same
    # pair on every relevant channel before remapping the reference only.
    pairs = {(ramp(rendered, c), ramp(cell, c)) for c in channels}
    if light and background == (0, 120, 212):
        # The focused DEVICE rows in the RES and CAP captures use 143
        # in the red channel. Other backgrounds still require the old ramp.
        focused = (0, 58, 102, 143, 182, 219, 255)
        if pairs == {(linear, focused)} or pairs == {(focused, linear)}:
            archived = focused
    if pairs == {(linear, archived)}:
        source_ramp, target_ramp = linear, archived
    elif pairs == {(archived, linear)}:
        source_ramp, target_ramp = archived, linear
    else:
        return rendered
    levels = list(range(256))
    for source, target in zip(source_ramp, target_ramp, strict=True):
        levels[source] = target
    unchanged = list(range(256))
    return rendered.point(levels + unchanged * 2 if light else levels * 3)


def _matches(cell, text, face, height):
    count, bg = max(cell.getcolors(cell.width * cell.height))
    if count < cell.width * cell.height * 0.42:
        return False
    light = bg[2] - bg[0] > 80
    if not light and min(bg) < 200:
        return False
    actual = _ink(cell, bg, light)
    if actual is None:
        return False
    rendered = _render(text, face, height, bg, light)
    expected = _ink(_reference_tones(rendered, cell, bg, light), bg, light)
    if expected is None or expected.size != actual.size:
        return False
    diff = ImageChops.difference(expected, actual)
    return diff.histogram()[255] <= expected.histogram()[255] * 0.09


def _model_cell(image, y, split):
    cell = image.crop((287, y + 2, split - 1, y + 20))
    # Qt's keyboard focus rectangle inverts alternate pixels at x=287.
    # Only remove that single border when both adjacent columns are blue.
    bg = (0, 120, 212)
    if all(
        image.getpixel((286, y + 2 + i)) == image.getpixel((288, y + 2 + i)) == bg
        and cell.getpixel((0, i)) == ((255, 135, 43) if i % 2 else bg)
        for i in range(18)
    ):
        return cell.crop((1, 0, cell.width, cell.height))
    return cell


def picker_row(image, model, library):
    """Find a unique full model + library on the measured visible results grid."""
    require(image.size == (1343, 816), "unsupported picker geometry")
    dividers = [
        x
        for x in range(340, 980)
        if all(image.getpixel((x, y)) == (229, 229, 229) for y in (78, 90, 99))
    ]
    require(len(dividers) >= 2, "missing picker column boundaries")
    split, right = dividers[:2]
    require(
        365 <= split <= 620 and split + 65 <= right < 970, "unexpected picker columns"
    )
    matches = []
    for y in range(103, 751, 22):
        name = _model_cell(image, y, split)
        if not _matches(name, model, "Microsoft YaHei", 15):
            continue
        lib = image.crop((split + 1, y + 2, right - 1, y + 20))
        if _matches(lib, library, "Microsoft YaHei", 15):
            matches.append(y)
    require(len(matches) == 1, f"expected one exact visible row, found {len(matches)}")
    y = matches[0]
    color = image.getpixel((split - 5, y + 10))
    require(
        color == image.getpixel((right - 4, y + 10)),
        "inconsistent picker row highlight",
    )
    return {
        "point": (split - 10, y + 10),
        "highlight": color,
        "selected": color == (240, 240, 240) or color[2] - color[0] > 80,
    }


def package_matches(image, package):
    return _matches(image.crop((1030, 739, 1295, 758)), package, "SimSun", 15)


def verify_selection(image, model, library, package):
    row = picker_row(image, model, library)
    require(row["selected"], "exact picker row not highlighted")
    if model in ("RES", "CAP"):
        # The two libraries share a default package. Its preview alone cannot
        # distinguish a hovered DEVICE row from a selected DEVIEEE row.
        split = row["point"][0] + 10
        for y in range(103, 751, 22):
            if y + 10 == row["point"][1]:
                continue
            color = image.getpixel((split - 5, y + 10))
            if color == (240, 240, 240) or color[2] - color[0] > 80:
                require(
                    not _matches(
                        _model_cell(image, y, split),
                        model,
                        "Microsoft YaHei",
                        15,
                    ),
                    "another same-name row highlighted",
                )
    require(
        package_matches(image, package),
        "package preview mismatch",
    )
    return row


def palette_selected(image, model):
    """The native list has a blue selection; verify the entire white label."""
    require(image.width >= 1100 and image.height >= 700, "small main window")
    bands = []
    for y in range(190, image.height - 50):
        r, g, b = image.getpixel((195, y))
        if b > 160 and b - r > 100 and g > 60:
            if not bands or bands[-1][1] != y:
                bands.append([y, y + 1])
            else:
                bands[-1][1] += 1
    for top, bottom in bands:
        if 14 <= bottom - top <= 19 and _matches(
            image.crop((90, top, 203, bottom)), model, "Microsoft Sans Serif", 13
        ):
            return True
    return False


def canvas_state(image):
    """Detect a placement ghost only inside the drawing, never in tool palettes."""
    require(image.width >= 1100 and image.height >= 700, "unexpected canvas")
    x, y = 216, 180
    r, g, b = image.crop((x, y, image.width - 24, image.height - 58)).split()
    high = lambda v: 255 if v > 200 else 0
    magenta = ImageChops.darker(
        ImageChops.darker(r.point(high), b.point(high)),
        g.point(lambda v: 255 if v < 130 else 0),
    )
    box = magenta.getbbox()
    if box is None:
        return None
    count = magenta.histogram()[255]
    left, top, right, bottom = box
    require(
        count >= 12 and right - left >= 6 and bottom - top >= 6,
        "ambiguous magenta pixels",
    )
    return (left + x, top + y, right + x, bottom + y, count)


def moving_preview(first, second, start, end):
    require(first and second, "missing placement preview")
    dx, dy = end[0] - start[0], end[1] - start[1]
    require(max(abs(dx), abs(dy)) >= 60, "move too small to distinguish preview")
    for box, pt in ((first, start), (second, end)):
        l, t, r, b, _ = box
        require(
            l - 24 <= pt[0] <= r + 24 and t - 24 <= pt[1] <= b + 24,
            "preview not at pointer",
        )
    require(
        all(
            abs(second[i] - first[i] - delta) <= 14
            for i, delta in enumerate((dx, dy, dx, dy))
        )
        and 0.65 <= first[4] / second[4] <= 1.55,
        "preview did not track pointer",
    )
