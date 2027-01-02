"""Measured devices for the private offline writer, independent of picker support."""

from dataclasses import dataclass
from typing import NamedTuple

from .drawing.base import GRID
from .passive_calibration import PROFILES as PASSIVES


class Pin(NamedTuple):
    name: str
    number: str
    x: int
    y: int
    direction: str = "passive"

    @property
    def hidden(self):
        # Only the two implicit supplies on the measured DIL40 are power pins.
        return self.direction == "power"


@dataclass(frozen=True)
class Profile:
    package: str | None
    reference: str
    value: str
    properties: dict[str, str]
    pins: tuple[Pin, ...]
    value_pattern: str
    value_format: str
    default_angle: int = 0
    # Reserved grid extents including labels, relative to an asymmetric anchor.
    bounds: tuple[int, int, int, int] | None = None


_VALUES = {
    "RES": (r"(?:10k|[1-9][0-9]{2,4})", "100..99999 ohms or 10k"),
    "CAP": (r"[1-9][0-9]{0,4}nF", "1nF..99999nF"),
}
PROFILES = {
    model: Profile(
        p.package,
        p.reference,
        p.value,
        p.properties,
        tuple(Pin(name, name, x, 0) for name, x in p.pins),
        *_VALUES[model],
    )
    for model, p in PASSIVES.items()
}
# Only the complete D1/R1 control supplies the CDB pin list. Its two visible
# pins have names but no package numbers. Do not synthesize a footprint.
LED = "LED-RED"
PROFILES[LED] = Profile(
    None,
    "D1",
    LED,
    {
        "MODFILE": "LEDA",
        "VF": "2.2V",
        "IMAX": "10mA",
        "BV": "4V",
        "RS": "3",
        "ROFF": "100k",
        "TLITMIN": "0.1ms",
        "DRIVE": "1",
    },
    (Pin("A", "", 0, 508000), Pin("K", "", 0, -508000)),
    LED,
    LED,
    default_angle=270,
)

# LogicParts has named contacts only. Native slot order is output, input.
INVERTER = "NOT"
PROFILES[INVERTER] = Profile(
    None,
    "U1",
    INVERTER,
    {"PRIMITIVE": "DIGITAL,INVERTER"},
    (Pin("Q", "", 3 * GRID, 0, "output"), Pin("D", "", -3 * GRID, 0, "input")),
    INVERTER,
    INVERTER,
)

MCU = "AT89C51"


def _dil40_pins():
    """Native CDB slot order, including the non-sequential P3 and P2 slots."""

    def pin(name, number, x, y, direction="bidir"):
        return Pin(name, str(number), x * GRID, y * GRID, direction)

    functions = ("RXD", "TXD", "$INT0$", "$INT1$", "T0", "T1", "$WR$", "$RD$")
    return (
        pin("XTAL2", 18, -2, -4, "output"),
        pin("XTAL1", 19, -2, -1, "input"),
        pin("ALE", 30, -2, -14, "output"),
        pin("$EA$", 31, -2, -15, "input"),
        pin("$PSEN$", 29, -2, -13, "output"),
        pin("RST", 9, -2, -8, "input"),
        *(pin(f"P0.{i}/AD{i}", 39 - i, 16, -1 - i) for i in range(8)),
        *(pin(f"P1.{i}", 1 + i, -2, -19 - i) for i in range(8)),
        *(
            pin(f"P3.{i}/{functions[i]}", 10 + i, 16, -19 - i)
            for i in (0, 1, 2, 3, 4, 7, 6, 5)
        ),
        # The symbol coordinates are checked against the control, never routed.
        pin("VCC", 40, 7, 2, "power"),
        pin("GND", 20, 7, -29, "power"),
        *(
            pin(f"P2.{i}/A{8 + i}", 21 + i, 16, -10 - i)
            for i in (7, 0, 1, 2, 3, 4, 5, 6)
        ),
    )


PROFILES[MCU] = Profile(
    "DIL40",
    "U1",
    MCU,
    {
        "PRIMITIVE": "DIGITAL",
        "PACKAGE": "DIL40",
        "TRACE_DEFAULT": "1",
        "MODDLL": "MCS8051.DLL",
        "CLOCK": "12MHz",
        "DBG_TRACE": "0",
        "DBG_FETCH": "0",
        "CODEGEN": "ASEM51",
        "X2": "0",
        "HWDOG": "0",
        "ROM": "4096",
        "IRAM": "256",
        "XRAM": "0",
        "EEPROM": "0",
        "ITFMOD": "AT89",
    },
    _dil40_pins(),
    MCU,
    MCU,
    bounds=(-2, -29, 16, 2),
)


def implicit_rails(parts):
    return {
        part["reference"] + "." + pin.name: pin.name
        for part in parts
        for pin in PROFILES[part["model"]].pins
        if pin.hidden
    }


def native_angle(model, degrees):
    """Preserve the recorded signed orientation of the sole LED control."""
    return -90 if model == LED and degrees == 270 else degrees
