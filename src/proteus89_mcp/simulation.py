"""Decode Proteus 8.9 SP2's painted animation pane. No wall-clock estimates."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache

from . import winapi


@dataclass(frozen=True)
class Reading:
    state: str
    raw: str | None = None
    seconds: Decimal | None = None
    resolution: Decimal | None = None
    timer_breakpoint: bool = False


def parse_time(text: str) -> tuple[Decimal, Decimal]:
    """Return the displayed seconds and least displayed increment, not solver precision."""
    match = re.fullmatch(r"([0-9]{1,6}):([0-5][0-9]):([0-5][0-9])\.([0-9]{6})", text)
    if match:
        h, m, s, us = match.groups()
        return Decimal(int(h)*3600 + int(m)*60 + int(s)) + Decimal("0." + us), Decimal("1e-6")
    match = re.fullmatch(r"([0-9]{1,6}\.[0-9]{9})s", text)
    if match:
        return Decimal(match[1]), Decimal("1e-9")
    raise ValueError("unsupported simulation time format")


@lru_cache(maxsize=1)
def _templates():
    """Render the measured Windows font locally. Each column is 16 green samples."""
    import win32gui
    import win32ui
    from PIL import Image

    texts = ["ANIMATING: ", "PAUSED: ", " (CPU load", "Execution timer breakpoint: ", "VSM debugging session has ended.",
             *"0123456789.:s"]
    result = {}
    handle = win32gui.GetDC(0)
    dc = bitmap = None
    try:
        screen = win32ui.CreateDCFromHandle(handle)
        dc = screen.CreateCompatibleDC()
        bitmap = win32ui.CreateBitmap()
        bitmap.CreateCompatibleBitmap(screen, 320, 16)
        dc.SelectObject(bitmap)
        font = win32ui.CreateFont({"name": "Microsoft Sans Serif", "height": -13, "weight": 400})
        dc.SelectObject(font)
        dc.SetTextColor(0)
        dc.SetBkColor(0xffffff)
        for token in texts:
            width, height = dc.GetTextExtent(token)
            if height != 16 or width > 320:
                return {}
            dc.FillSolidRect((0, 0, 320, 16), 0xffffff)
            dc.TextOut(0, 0, token)
            image = Image.frombytes("RGB", (320, 16), bitmap.GetBitmapBits(True), "raw", "BGRX", 0, 1)
            pixels = image.getchannel(1).load()
            result[token] = bytes(pixels[x, y] for x in range(width) for y in range(16))
    finally:
        if dc is not None:
            dc.DeleteDC()
        if bitmap is not None:
            win32gui.DeleteObject(bitmap.GetHandle())
        win32gui.ReleaseDC(0, handle)
    return result


def decode_pane(image) -> Reading | None:
    """Reject ambiguous glyphs, truncated units and uncalibrated layouts."""
    if image.height != 18 or not 160 <= image.width <= 2048:
        return None
    import win32gui
    import win32ui
    try:
        templates = _templates()
    except (win32ui.error, win32gui.error) as exc:
        raise winapi.WinApiError("status font unavailable") from exc
    if not templates:
        return None
    green = image.getchannel("G").load()
    background = [green[0, y] for y in range(1, 17)]
    if min(background) < 175:
        return None

    # Both active text colours have green=64. Correct for the vertical gradient.
    def normalized(ink):
        return [round(255 * (green[x, y+1]-ink) / (bg-ink))
                for x in range(min(image.width, 310)) for y, bg in enumerate(background)]

    values = normalized(64)

    def matches(token, offset):
        target = templates[token]
        if offset + len(target) > len(values):
            return False
        return all(abs(values[offset+i] - v) <= 32 for i, v in enumerate(target))

    offset = 2*16
    if matches("ANIMATING: ", offset):
        state, prefix = "running", "ANIMATING: "
    elif matches("PAUSED: ", offset):
        state, prefix = "paused", "PAUSED: "
    else:
        ended = "VSM debugging session has ended."
        left = (image.width - len(templates[ended])//16)//2
        values = normalized(0)
        if left >= 0 and matches(ended, left*16):
            return Reading("idle")
        if not matches("Execution timer breakpoint: ", offset):
            return None
        state, prefix = "paused", "Execution timer breakpoint: "
    offset += len(templates[prefix])
    raw = ""
    while len(raw) < 24:
        if state == "running" and matches(" (CPU load", offset):
            break
        if state == "paused" and offset < len(values) and min(values[offset:]) >= 240:
            break
        found = [t for t in "0123456789.:s" if matches(t, offset)]
        if len(found) != 1:
            return Reading(state)
        raw += found[0]
        offset += len(templates[found[0]])
    else:
        return Reading(state)
    try:
        seconds, resolution = parse_time(raw)
    except ValueError:
        return Reading(state)
    return Reading(state, raw, seconds, resolution, prefix == "Execution timer breakpoint: ")


def read_animation(hwnd: int, pid: int) -> tuple[Reading | None, str | None]:
    try:
        image = winapi.capture_animation_pane(hwnd, pid)
        reading = decode_pane(image)
        return reading, None if reading else "unrecognized_pane"
    except (winapi.WinApiError, OSError, RuntimeError, ValueError) as exc:
        return None, str(exc)
