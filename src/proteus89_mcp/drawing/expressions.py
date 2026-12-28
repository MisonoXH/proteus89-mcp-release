"""Append native expressions to the calibrated dual-axis Rescap TIME chart."""

import re
import struct
from dataclasses import replace
from hashlib import sha256

from ..graph_records import _members, _pack, _references, catalog
from ..pdsprj_reader import _parse_dsn, _read_pstr
from .base import _pstr

RESCAP_SHA = "c7fd40766e97aa617496ce5f017fe82a455a62198fe5df4e424f585255c675bf"
FORMULAS = {"P2-P1": 2, "(P1-P2)*P3": 3}


def append(blob, number, expressions):
    """Reuse existing named inputs and preserve every other graph and the CDB."""
    if sha256(blob).hexdigest() != RESCAP_SHA or type(number) != int or number != 3:
        raise ValueError("requires the calibrated Rescap graph 3")
    d, c = _members(blob)
    graphs = catalog(d)
    g = graphs[2]
    columns = {curve.column.casefold() for curve in g.curves}
    if (
        not expressions
        or len(expressions) > len(FORMULAS)
        or len(set(expressions.values())) != len(expressions)
    ):
        raise ValueError("expected one or two distinct formulas")
    for alias, expr in expressions.items():
        if (
            expr not in FORMULAS
            or not re.fullmatch("[A-Za-z][A-Za-z0-9_]{0,15}", alias)
            or alias.casefold() in columns | {"time"}
        ):
            raise ValueError("unsupported formula or invalid/duplicate column")
        columns.add(alias.casefold())
    # The two-axis layout has 182 bytes between the axis key and curve count.
    start = d.index(b"\x04TIME", g.start, g.stop) + 5 + 182
    stop = g.stop - 3
    if d[start : start + 2] != b"\x04\x00" or d[stop : g.stop] != b"\x01\x00\x01":
        raise ValueError("unexpected graph layout")
    power = graphs[1].curves[0]
    delta = g.curves[2]
    sources = [(i["id"], i["ref"]) for i in power.inputs]
    if (
        power.expression != "(P1-P2)*P3"
        or delta.expression != "P1-P2"
        or delta.inputs != power.inputs[:2]
        or [ref for _, ref in sources] != ["INPUT", "R1(2)", "ICAP"]
        or [g.curves[i].inputs[0]["id"] for i in (0, 1, 3)]
        != [key for key, _ in sources]
    ):
        raise ValueError("source binding mismatch")
    payload = bytearray(struct.pack("<H", len(g.curves) + len(expressions)))
    pos = start + 2
    for curve in g.curves:
        ((cache, points),) = curve.blocks
        if (
            d[cache - 8 : cache - 4] != struct.pack("<I", 1)
            or d[pos : pos + 2] != b"\x00\xff"
        ):
            raise ValueError("unexpected TIME cache")
        payload += d[pos : cache - 8] + bytes(4)
        if curve == delta:
            _, font_at = _read_pstr(d, pos + 2)
            font = d[font_at : font_at + 51]
        pos = cache + points * 16
    if pos != stop:
        raise ValueError("unexpected TIME trailer")
    bindings = []
    for i, (alias, expr) in enumerate(expressions.items(), 1):
        style = bytearray(font)
        # Continue the measured left legend's 62-unit row spacing.
        struct.pack_into("<i", style, 4, struct.unpack_from("<i", font, 4)[0] - 62 * i)
        payload += b"\x00\xff" + _pstr(alias) + style + _pstr(expr)
        inputs = power.inputs[: FORMULAS[expr]]
        for item in inputs:
            payload += _pstr(item["id"]) + _pstr(item["ref"])
        payload += bytes(2 * (4 - len(inputs))) + struct.pack("<HHI", 0, 16, 0)
        bindings.append(dict(column=alias, expression=expr, inputs=inputs))

    def shift(offset):
        if start <= offset < stop:
            raise ValueError("graph overlaps a circuit reference")
        return offset + (len(payload) - (stop - start) if offset >= stop else 0)

    data = bytearray(d[:start] + payload + d[stop:])
    refs = _references(d, _parse_dsn(d))
    for r in refs:
        struct.pack_into("<I", data, shift(r.slot), shift(r.target))
    result = bytes(data)
    if _references(result, _parse_dsn(result)) != [
        replace(r, owner=shift(r.owner), slot=shift(r.slot), target=shift(r.target))
        for r in refs
    ]:
        raise ValueError("relocation mismatch")
    after = catalog(result)
    if (
        len(after) != 3
        or after[:2] != graphs[:2]
        or after[2].curves[:4] != [replace(v, blocks=[]) for v in g.curves]
    ):
        raise ValueError("unexpected change to retained curves")
    for v, want in zip(after[2].curves[4:], bindings, strict=True):
        if (v.column, v.expression, v.inputs, v.side, v.blocks) != (
            want["column"],
            want["expression"],
            want["inputs"],
            "left",
            [],
        ):
            raise ValueError("new expression mismatch")
    return _pack(blob, result, c), bindings
