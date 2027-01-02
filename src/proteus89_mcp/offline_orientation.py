"""Measured instance labels for absolute, unmirrored orientations."""

import struct
from dataclasses import replace

from .offline_devices import INVERTER, LED, MCU, PROFILES, native_angle
from .pdsprj_reader import _parse_label_forward
from .picker import require

# Offsets in 10 nm units relative to the saved anchor. The last two labels
# share a position. Only the ID byte at xy+10 varies in these four records.
# See docs/offline-layout-1.2.md for the native controls and their digests.
#           x     ID y  value y  name/properties y   ID byte
_LABELS = {
    INVERTER: {0: (-274320, 401320, -401320, -655320, 0)},
    MCU: {0: (-20320, 20320, -6878320, -7132320, 0)},
    LED: {270: (-325120, 325120, -325120, -579120, 0)},
    "RES": {
        0: (-274320, 121920, -121920, -375920, 0),
        90: (248920, 528320, 147320, -106680, 2),
        180: (-528320, 121920, -121920, -375920, 0),
        270: (248920, 274320, -106680, -360680, 2),
    },
    "CAP": {
        0: (-274320, 274320, -274320, -528320, 0),
        90: (401320, 274320, -106680, -360680, 2),
        180: (-274320, 274320, -274320, -528320, 0),
        270: (401320, 274320, -106680, -360680, 2),
    },
}
OFFLINE_ANGLES = {model: tuple(rows) for model, rows in _LABELS.items()}


def _positions(model, angle, anchor):
    require(angle in OFFLINE_ANGLES.get(model, ()), "unmeasured instance orientation")
    dx, id_y, value_y, other_y, style = _LABELS[model][angle]
    x, y = anchor
    return (
        ("COMPONENT ID", x + dx, y + id_y, style),
        ("COMPONENT VALUE", x + dx, y + value_y, 2),
        ("SUBCKT NAME", x + dx, y + other_y, 2),
        ("PROPERTIES", x + dx, y + other_y, 0),
    )


def check_labels(data, start, model, angle, anchor):
    """Verify the whole label chain on the template and the encoded instance."""
    fields = []
    for kind, x, y, style in _positions(model, angle, anchor):
        label = _parse_label_forward(data, start)
        require(label and label["kind"] == kind, "unexpected device label chain")
        xy = start + 2 + data[start + 1]
        require(
            (label["x"], label["y"], data[xy + 10]) == (x, y, style),
            "device label layout does not match orientation",
        )
        fields.append(xy)
        start = label["end"]
    return fields


def oriented_device(device, angle):
    """Prepare an instance on a private buffer. Sheet translates it to its final anchor."""
    data = device.template
    default = PROFILES[device.kind].default_angle
    require(
        device.angle == native_angle(device.kind, default) * 10
        and len(device.pins) == len(PROFILES[device.kind].pins),
        "unexpected template orientation or pin count",
    )
    fields = check_labels(data, 1, device.kind, default, device.anchor)
    if angle == default:
        return device
    require(
        len(device.pins) == 2 and angle in OFFLINE_ANGLES[device.kind],
        "unmeasured instance orientation",
    )
    # The same two-pin instance header as drawing.gate_records._instance.
    header = len(data) - 25 - 4 * len(device.pins)
    require(
        struct.unpack_from("<iihH", data, header) == (*device.anchor, 0, 0),
        "unexpected template anchor, angle or mirror",
    )
    raw = bytearray(data)
    positions = _positions(device.kind, angle, device.anchor)
    for xy, (_, x, y, _) in zip(fields, positions, strict=True):
        struct.pack_into("<ii", raw, xy, x, y)
    raw[fields[0] + 10] = positions[0][3]
    struct.pack_into("<h", raw, header + 8, angle * 10)
    return replace(device, template=bytes(raw), angle=angle * 10)
