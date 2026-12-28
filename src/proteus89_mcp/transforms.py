"""Circuit IR units, exact 8.9 quarter turns and generic affine algebra.

Coordinates:
- Native Proteus DSN coordinates are signed integers in 10 nm units.  One
  native unit = 1e-5 mm (0.1 in = 254000 units).
- Public Circuit IR coordinates are millimetres (same numeric value as native
  values divided by 100000).
- Device-local, sheet, and MCP coordinates are distinct named spaces.  Only
  the orthogonal 8.9 orientations have been calibrated on native fixtures.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

NATIVE_UNITS_PER_MM = 100000.0
MM_PER_NATIVE_UNIT = 1.0 / NATIVE_UNITS_PER_MM


def native_to_mm(value: float) -> float:
    """Convert Proteus native DSN coordinates (10 nm units) to millimetres."""
    return float(value) * MM_PER_NATIVE_UNIT


def mm_to_native(value_mm: float) -> int:
    """Convert millimetres back to the integer native coordinate grid."""
    return int(round(float(value_mm) * NATIVE_UNITS_PER_MM))


@dataclass(frozen=True)
class Point2D:
    x: float
    y: float

    def __add__(self, other: "Point2D") -> "Point2D":
        return Point2D(self.x + other.x, self.y + other.y)

    def __sub__(self, other: "Point2D") -> "Point2D":
        return Point2D(self.x - other.x, self.y - other.y)


@dataclass(frozen=True)
class Affine2D:
    """x' = a*x + b*y + tx; y' = c*x + d*y + ty.

    General counterclockwise rotation in a Cartesian y-up frame.
    """

    a: float = 1.0
    b: float = 0.0
    c: float = 0.0
    d: float = 1.0
    tx: float = 0.0
    ty: float = 0.0

    @classmethod
    def identity(cls) -> "Affine2D":
        return cls()

    @classmethod
    def translation(cls, dx: float, dy: float) -> "Affine2D":
        return cls(tx=dx, ty=dy)

    @classmethod
    def scaling(cls, sx: float, sy: float | None = None) -> "Affine2D":
        return cls(a=sx, d=sx if sy is None else sy)

    @classmethod
    def rotation_deg(cls, degrees: float) -> "Affine2D":
        radians = math.radians(degrees)
        c, s = math.cos(radians), math.sin(radians)
        return cls(a=c, b=-s, c=s, d=c)

    @classmethod
    def mirror_x(cls) -> "Affine2D":
        """Reflect the y axis (x -> -x), i.e. mirror across the y axis."""
        return cls(a=-1.0)

    @classmethod
    def mirror_y(cls) -> "Affine2D":
        """Reflect the x axis (y -> -y), i.e. mirror across the x axis."""
        return cls(d=-1.0)

    def apply(self, point: Point2D | tuple[float, float]) -> Point2D:
        if not isinstance(point, Point2D):
            point = Point2D(float(point[0]), float(point[1]))
        return Point2D(self.a * point.x + self.b * point.y + self.tx,
                       self.c * point.x + self.d * point.y + self.ty)

    def then(self, other: "Affine2D") -> "Affine2D":
        """Apply this transform first, then ``other`` (matrix: other ∘ this)."""
        return Affine2D(
            a=other.a * self.a + other.b * self.c,
            b=other.a * self.b + other.b * self.d,
            c=other.c * self.a + other.d * self.c,
            d=other.c * self.b + other.d * self.d,
            tx=other.a * self.tx + other.b * self.ty + other.tx,
            ty=other.c * self.tx + other.d * self.ty + other.ty,
        )

    def inverse(self) -> "Affine2D":
        det = self.a * self.d - self.b * self.c
        if abs(det) < 1e-15:
            raise ValueError("singular affine transform has no inverse")
        a, b, c, d = self.d / det, -self.b / det, -self.c / det, self.a / det
        return Affine2D(a=a, b=b, c=c, d=d,
                        tx=-(a * self.tx + b * self.ty),
                        ty=-(c * self.tx + d * self.ty))

    def is_close(self, other: "Affine2D", tolerance: float = 1e-9) -> bool:
        return all(abs(getattr(self, k) - getattr(other, k)) <= tolerance
                   for k in ("a", "b", "c", "d", "tx", "ty"))


def orient_native(x: int, y: int, angle_tenths: int, mirror_bits: int) -> tuple[int, int]:
    """8.9 local vector to sheet offset, in integer units. Translate separately.

    File order is local X/Y reflection followed by positive CCW rotation.
    A UI reflection may also move the anchor and negate the stored angle.
    """
    if mirror_bits not in (0, 1, 2, 3) or angle_tenths % 900 or abs(angle_tenths) > 3600:
        raise ValueError("unverified Proteus orientation")
    if mirror_bits & 1:
        x = -x
    if mirror_bits & 2:
        y = -y
    for _ in range((angle_tenths // 900) % 4):
        x, y = -y, x
    return x, y


def mirror_two_pin_native(
    anchor: tuple[int, int],
    local_pins: tuple[tuple[int, int], tuple[int, int]],
    angle_tenths: int,
    mirror_bits: int,
    axis: str,
) -> tuple[tuple[int, int], int, int]:
    """Reflect around the two-pin midpoint, as measured on BAT1 and RF2.

    The UI names the sheet coordinate that changes sign. In file order this
    negates the angle and toggles one local mirror bit. Keep twice the pivot
    coordinate integral, even when the midpoint falls between native units.
    """
    if axis not in ("X", "Y") or len(local_pins) != 2 or local_pins[0] == local_pins[1]:
        raise ValueError("expected X or Y and two distinct pin positions")
    index = 0 if axis == "X" else 1
    offsets = [orient_native(x, y, angle_tenths, mirror_bits) for x, y in local_pins]
    result = list(anchor)
    result[index] += offsets[0][index] + offsets[1][index]
    return (result[0], result[1]), -angle_tenths, mirror_bits ^ (1 << index)
