"""Pin the no-SDK path without opening the desktop."""

from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from proteus89_mcp import controller, mcu
from proteus89_mcp.capture import capture, replay
from proteus89_mcp.config import Settings
from proteus89_mcp.design import ChaserPlan, generate
from proteus89_mcp.drawing.chaser import CLOCK, HEX, WORK
from proteus89_mcp.simlog import _prompt

DATA = b":0100000002FD\n"
EOF = b":00000001FF\n"


def test_hex_out_of_order():
    assert mcu.validate_hex(b":0100010003FB\n" + DATA + EOF) == b"\x02\x03"


@pytest.mark.parametrize(
    "raw",
    [
        DATA,
        EOF,
        DATA + EOF + EOF,
        DATA + DATA + EOF,
        DATA.replace(b"FD", b"FC") + EOF,
        b":0100010003FB\n" + EOF,
        b":0110000002ED\n" + EOF,
        b":020000040000FA\n" + EOF,
        b":1100000002ED\n" + EOF,
        b"garbage\n" + EOF,
    ],
)
def test_reject_bad_hex(raw):
    with pytest.raises(ValueError):
        mcu.validate_hex(raw)


@pytest.mark.parametrize(
    "extra",
    [
        dict(clock_mhz=7),
        dict(clock_mhz="6"),
        dict(program="x.hex"),
        dict(clock_mhz=True),
    ],
)
def test_no_arbitrary_program_or_clock(extra):
    with pytest.raises(ValueError):
        ChaserPlan(kind="at89c51", **extra)


def test_prompt_is_specific():
    d = NS(cls="#32770", title="Vsm调试器")
    c = NS(
        cls="Static",
        cid=512,
        text="Fatal simulation error(s) encountered\n\nView the simulation log?",
    )
    controls = [
        c,
        NS(cls="Button", cid=208, text="是(&Y)", enabled=True, hwnd=56),
        NS(cls="Button", cid=209, text="否(&N)", enabled=True),
    ]
    assert _prompt(d, controls) == 56
    assert not _prompt(d, controls[:-1])
    c.text = "Save current project?"
    assert not _prompt(d, controls)


def test_direct_sdf_waits_for_backfill(monkeypatch):
    error = controller.SdfFormatError("*PROPERTIES,XXXXX")
    calls = iter(
        [None, NS(source_sha256="hash", encoding="ascii", to_dict=lambda **kwargs: {})]
    )

    def reader(_):
        item = next(calls)
        if not item:
            raise error
        return item

    monkeypatch.setattr(controller, "read_sdf_file", reader)
    assert (
        controller.Controller._export_result("a", "a", False, direct_file=True)[
            "sha256"
        ]
        == "hash"
    )


def row(t, active):
    return dict(
        x=str(t), values=[dict(level="0" if i == active else "1") for i in range(8)]
    )


@pytest.mark.parametrize(
    "fault", ["order", "gap", "short", "multiple", "unknown", "rate", None]
)
def test_timing_checks(fault):
    rows = [row(0, None)]
    for i in range(21):
        t = 0.00039 + i * 0.21453
        if i:
            rows.append(row(t - 5e-10, None))
        rows.append(row(t, i % 8))
    rows.append(row(4.5, 4))
    if fault == "order":
        rows[3] = row(rows[3]["x"], 3)
    if fault == "gap":
        rows[2]["x"] = "0.2"
    if fault == "short":
        rows.pop()
    if fault == "multiple":
        rows[1]["values"][1]["level"] = "0"
    if fault == "unknown":
        rows[1]["values"][1]["level"] = "X"
    if fault == "rate":
        rows[1]["x"] = "0.002"
    if fault:
        with pytest.raises(ValueError):
            mcu.timing(rows, "12MHz")
    else:
        assert mcu.timing(rows, "12MHz")["full_cycles"] == 2


@pytest.mark.skipif(
    not CLOCK.exists() or not HEX.exists(), reason="local MCU calibration required"
)
@pytest.mark.parametrize("mhz", [6, 12])
def test_mcu_preview_sidecar_and_changed_hex(tmp_path, mhz):
    cfg = Settings(tmp_path, (tmp_path, WORK), tmp_path / "out")
    plan = ChaserPlan(kind="at89c51", clock_mhz=mhz)
    preview = generate(cfg, plan)
    assert not cfg.artifact_dir.exists()
    assert preview["parts"] == 18 and preview["firmware"]["clock"] == f"{mhz}MHz"
    assert preview["pins"] == dict(mcu.PINS)
    with pytest.raises(ValueError):
        generate(cfg, plan, True, "bad")
    saved = generate(cfg, plan, True, preview["project_sha256"])
    path = Path(saved["project_path"])
    side = path.with_name(mcu.NAME)
    assert side.read_bytes() == HEX.read_bytes()
    assert len(mcu.validate_hex(side.read_bytes())) == 74
    con = controller.Controller(cfg)
    assert capture(con, path, 1, False, None)["firmware"] == preview["firmware"]
    side.write_bytes(DATA + EOF)
    with pytest.raises(ValueError, match="unverified demo firmware"):
        capture(con, path, 1, True, preview["project_sha256"])
    assert not (cfg.artifact_dir / "waveforms").exists()


evidence = CLOCK.parent / "waveforms/p2-replay"


@pytest.mark.skipif(
    not (evidence / "capture.json").exists(),
    reason="local P2 waveform evidence required",
)
@pytest.mark.parametrize("fault", ["hex", "sdf", "metadata", "none"])
def test_replay_p2(tmp_path, fault):
    import shutil

    folder = tmp_path / "copy"
    shutil.copytree(evidence, folder)
    cfg = Settings(tmp_path, (tmp_path,), tmp_path / "out")
    if fault == "none":
        page = replay(cfg, folder, 0, 100, None)
        assert page["chaser"]["assertions"] == 21 and page["total"] == 43
        return
    if fault == "hex":
        (folder / "repeat" / mcu.NAME).write_bytes(DATA + EOF)
    elif fault == "sdf":
        sdf = folder / "repeat/native.SDF"
        sdf.write_bytes(sdf.read_bytes().replace(b"PROGRAM=P2.hex", b"PROGRAM=P3.hex"))
    else:
        import json

        p = folder / "capture.json"
        report = json.loads(p.read_text("utf8"))
        report["chaser"]["assertions"] = 3
        p.write_text(json.dumps(report), "utf8")
    with pytest.raises(ValueError):
        replay(cfg, folder, 0, 1, None)


@pytest.mark.parametrize(
    "owned,previous", [(False, set()), (True, {101}), (True, set())]
)
def test_failure_evidence_bound_to_owned_new_dialog(
    tmp_path, monkeypatch, owned, previous
):
    from proteus89_mcp import simlog

    dialog = NS(enabled=True, hwnd=101,title="Vsm调试器")
    target = NS(
        owned=owned,
        project_verified=True,
        project_path=tmp_path / "Circuit.pdsprj",
        pid=5,
        hwnd=2,
    )
    con = NS(target=target, _require_unblocked_main=lambda: None)
    clicks = []
    monkeypatch.setattr(simlog.ui, "list_dialogs", lambda _: [dialog])
    monkeypatch.setattr(
        simlog.ui,
        "list_controls",
        lambda *a, **k: [NS(cls="LX_APPLN_DClkNoDC", text="Log Window", hwnd=10)],
    )
    monkeypatch.setattr(simlog, "_prompt", lambda *a: 56)
    monkeypatch.setattr(simlog.ui, "find_child_button", lambda *a: 56)
    monkeypatch.setattr(simlog.ui, "click_window_message", clicks.append)
    monkeypatch.setattr(
        simlog.ui, "get_window_text", lambda _: "Circuit - SIMULATION ERROR LOG"
    )
    monkeypatch.setattr(simlog.ui, "find_descendant", lambda *a, **k: 42)
    monkeypatch.setattr(simlog, "_messages", lambda _: ["No program code loaded."])
    args = con, target, tmp_path, previous
    if previous:
        simlog.check_failure(*args)
    elif not owned:
        with pytest.raises(RuntimeError, match="unverified"):
            simlog.check_failure(*args)
    else:
        with pytest.raises(controller.ControllerError, match="No program code") as exc:
            simlog.check_failure(*args)
        assert exc.value.details["messages"] == ["No program code loaded."]
        assert (tmp_path / "simulation.json").is_file()
        assert clicks == [56]
        return
    assert not clicks and not (tmp_path / "simulation.json").exists()
