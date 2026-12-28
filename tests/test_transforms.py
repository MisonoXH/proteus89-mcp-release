from __future__ import annotations

import math

import pytest

from proteus89_mcp.transforms import (
    Affine2D,
    Point2D,
    mm_to_native,
    native_to_mm,
)


def test_native_coordinate_unit_is_ten_nanometres() -> None:
    assert native_to_mm(254000) == pytest.approx(2.54)  # 0.1 inch
    assert mm_to_native(2.54) == 254000
    assert mm_to_native(native_to_mm(-7112000)) == -7112000


def test_rotation_translation_composition_and_inverse() -> None:
    # This is generic affine algebra; it does not assert Proteus' angle sign.
    t = Affine2D.translation(10, 3).then(Affine2D.rotation_deg(90))
    p = t.apply(Point2D(0, 0))
    assert p.x == pytest.approx(-3)
    assert p.y == pytest.approx(10)
    q = t.apply(Point2D(1, 0))
    assert q.x == pytest.approx(-3)
    assert q.y == pytest.approx(11)
    back = t.inverse().apply(q)
    assert back.x == pytest.approx(1)
    assert back.y == pytest.approx(0)


def test_mirrors_are_involutions_and_order_is_explicit() -> None:
    mx = Affine2D.mirror_x()
    my = Affine2D.mirror_y()
    assert mx.apply(Point2D(2, 3)) == Point2D(-2, 3)
    assert my.apply(Point2D(2, 3)) == Point2D(2, -3)
    assert mx.then(mx).is_close(Affine2D.identity())
    rotated_then_mirror = Affine2D.rotation_deg(90).then(mx)
    mirror_then_rotated = mx.then(Affine2D.rotation_deg(90))
    assert not rotated_then_mirror.is_close(mirror_then_rotated)


def test_singular_transform_has_no_inverse() -> None:
    with pytest.raises(ValueError, match="singular"):
        Affine2D.scaling(0, 1).inverse()


def test_rotation_matrix_orthonormal() -> None:
    r = Affine2D.rotation_deg(37)
    assert r.a * r.a + r.c * r.c == pytest.approx(1.0)
    assert r.tx == 0 and r.ty == 0
    p = r.apply(Point2D(math.cos(0.3), math.sin(0.3)))
    assert math.hypot(p.x, p.y) == pytest.approx(1.0)
