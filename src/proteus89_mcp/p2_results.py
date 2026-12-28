"""Score the native event stream. The first channel is bit zero, independent of LED polarity."""

import math
from bisect import bisect_right
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

Byte = Annotated[int, Field(ge=0, le=255)]


class Sample(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    ms: float = Field(ge=0, le=10000, allow_inf_nan=False)
    value: Byte
    mask: int = Field(default=255, ge=1, le=255)


class P2Check(BaseModel):
    """Exact distinct byte sequence from t=0, timed samples and optional reset response."""

    model_config = ConfigDict(strict=True, extra="forbid")
    sequence: list[Byte] | None = Field(default=None, min_length=1, max_length=256)
    samples: list[Sample] = Field(default_factory=list, max_length=64)
    min_changes: int | None = Field(default=None, ge=1, le=99999)
    restart: bool = False
    reset_z_ns: float = Field(default=0, ge=0, le=1000, allow_inf_nan=False)

    @model_validator(mode="after")
    def specified(self):
        if not (self.sequence or self.samples or self.min_changes or self.restart):
            raise ValueError("empty port expectation")
        return self

    def preflight(self, span, width):
        if self.reset_z_ns and not self.restart:
            raise ValueError("reset_z_ns requires restart")
        if self.restart and not width:
            raise ValueError("restart check needs a reset pulse")
        if any(s.ms > span * 1000 + 1e-9 for s in self.samples):
            raise ValueError("port sample outside graph duration")


def evaluate(rows, span, width, check=None, *, single=False, port="P2"):
    """Digital samples hold until the next event. Equal timestamps use the last row."""
    issues = []

    def fail(code, **details):
        if len(issues) < 16:
            issues.append(dict(code=code, **details))

    if check:
        check.preflight(span, width)
    times = []
    events = []
    edges = []
    last_rst = None
    high_z = []
    stop = 0
    for index, row in enumerate(rows):
        t = float(row["x"])
        levels = [v["level"] for v in row["values"]]
        if len(levels) != 8 + bool(width):
            raise ValueError("wrong port bank width")
        if set(levels[:8]) - {"0", "1"}:
            stop = max(stop, index + 1)
            while (
                check
                and check.reset_z_ns
                and stop < len(rows)
                and any(v["level"] == "Z" for v in rows[stop]["values"][:8])
            ):
                stop += 1
            duration = (float(rows[stop]["x"]) - t) * 1e9 if stop < len(rows) else None
            if (
                "Z" in levels[:8]
                and "X" not in levels[:8]
                and check
                and check.reset_z_ns
                and last_rst == "1"
                and levels[8] == "1"
                and duration is not None
                and 0 <= duration <= check.reset_z_ns
                and all(v["level"] == "1" for v in rows[stop]["values"][:9])
            ):
                high_z.append(dict(time_s=t, duration_ns=duration, levels=levels[:8]))
            else:
                fail(f"unknown_{port.lower()}", time_s=t, levels=levels[:8])
            value = None
        else:
            value = int("".join(reversed(levels[:8])), 2)
        if not events or value != events[-1]:
            times.append(t)
            events.append(value)
        if width:
            rst = levels[8]
            if rst not in ("0", "1") or (last_rst is None and rst != "0"):
                fail("invalid_rst", time_s=t, level=rst)
            if last_rst is not None and rst != last_rst:
                edges.append(t)
            last_rst = rst
    end = float(rows[-1]["x"])
    if times[0] != 0 or not math.isclose(end, span, rel_tol=2e-9, abs_tol=1e-12):
        fail("incomplete_window", end_s=end, expected_s=span)
    result = dict(
        changes=len(events) - 1,
        first=events[0],
        last=events[-1],
        sequence=events[:256],
        truncated=len(events) > 256,
    )
    if high_z:
        result["reset_high_z"] = high_z[:16]
    if width:
        half = width / 1000
        # Graph Data may terminate just before a transition at the exact stop time.
        if single:
            if len(edges) != 2:
                fail("single_pulse_count", actual=len(edges))
        elif (
            not math.ceil(span / half - 1e-8) - 1
            <= len(edges)
            <= math.floor(span / half + 1e-8)
        ):
            fail("reset_edge_count", actual=len(edges))
        for i, t in enumerate(edges, 1):
            if abs(t - i * half) > 1e-8:
                fail("reset_edge_time", time_s=t, expected_s=i * half)
        rises = [t for t in edges[::2] if t + half <= end + 1e-9]
        restarts = 0
        # Observable response: from a driven byte to FF, then back to the
        # first post-boot byte before RST falls. No claim about the CPU's PC.
        boot = events[1] if len(events) > 1 and times[1] < half else None
        for t in rises:
            i = bisect_right(times, t)
            if check and check.reset_z_ns and i < len(events) and events[i] is None:
                i += 1
            ok = (
                boot not in (None, 255)
                and i + 1 < len(events)
                and events[bisect_right(times, t) - 1] not in (255, None)
                and events[i : i + 2] == [255, boot]
                and times[i + 1] < t + half
            )
            restarts += int(ok)
            if check and check.restart and not ok:
                fail("restart_not_observed", rise_s=t, boot_byte=boot)
        if check and check.restart and not rises:
            fail("no_complete_reset")
        result["reset"] = dict(
            half_ms=width,
            edges=len(edges),
            complete_pulses=len(rises),
            observed_restarts=restarts,
        )
    if check:
        if check.min_changes and len(events) - 1 < check.min_changes:
            fail("too_few_changes", minimum=check.min_changes)
        if check.sequence and check.sequence != events:
            fail("sequence_mismatch", expected=check.sequence)
        for sample in check.samples:
            t = sample.ms / 1000
            i = bisect_right(times, t) - 1
            value = events[i] if i >= 0 and t <= end else None
            if value is None or (value ^ sample.value) & sample.mask:
                fail("sample_mismatch", actual=value, **sample.model_dump())
    result.update(
        status="failed" if issues else "passed" if check else "observed", issues=issues
    )
    return result
