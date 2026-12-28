"""Exercise the STEP tool without starting Proteus or requiring commercial fixtures."""

import asyncio
import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from proteus89_mcp import step_native, stepping
from proteus89_mcp.config import Settings
from proteus89_mcp.controller import ControllerError
from proteus89_mcp.project import sha256_file
from proteus89_mcp.server import create_server


@pytest.fixture
def project(tmp_path, monkeypatch):
    src = tmp_path / "example.pdsprj"
    src.write_bytes(b"test fixture")
    monkeypatch.setitem(stepping.CASES, sha256_file(src), "Counter")
    monkeypatch.setattr(
        stepping, "_desktop", Mock(side_effect=AssertionError("native access"))
    )
    return Settings(tmp_path, (tmp_path,), tmp_path / "out"), src


@pytest.mark.parametrize(
    "us,steps", [(10, 1), (1, 1), (500, 1), (100, 0), (100, 4), (100, True), (100, 1.5)]
)
def test_bounds(project, us, steps):
    with pytest.raises(ValueError):
        stepping.run(*project, us, steps)


def test_preview_binding_and_read_only(project):
    cfg, src = project
    token = stepping.run(cfg, src.name)["plan_sha256"]
    assert not cfg.artifact_dir.exists()
    with pytest.raises(ControllerError, match="writable"):
        stepping.run(
            replace(cfg, read_only=True), src, confirm=True, expected_plan_sha256=token
        )
    other = src.with_name("other.pdsprj")
    other.write_bytes(src.read_bytes())
    for path, us, count in [(src, 100, 1), (src, 1000, 2), (other, 1000, 1)]:
        with pytest.raises(ValueError, match="Preview"):
            stepping.run(cfg, path, us, count, True, token)
    src.write_bytes(b"changed")
    with pytest.raises(ValueError, match="Unsupported"):
        stepping.run(cfg, src, confirm=True, expected_plan_sha256=token)
    stepping._desktop.assert_not_called()


def test_firmware_is_rechecked(project, monkeypatch):
    cfg, src = project
    hex_file = src.with_name("P2.hex")
    hex_file.write_bytes(b"test hex")
    monkeypatch.setattr(stepping.reopened, "INPUT", sha256_file(src))
    monkeypatch.setattr(stepping.mcu, "SHA256", sha256_file(hex_file))
    token = stepping.run(cfg, src)["plan_sha256"]
    hex_file.write_bytes(b"changed")
    with pytest.raises(ValueError, match="P2.hex"):
        stepping.run(cfg, src, confirm=True, expected_plan_sha256=token)
    stepping._desktop.assert_not_called()


@pytest.mark.parametrize("overshoot", [600, 850])
def test_first_wrong_delta_stops_dispatch(tmp_path, monkeypatch, overshoot):
    trial = step_native.Trial(Mock(), tmp_path / "copy.pdsprj", {"delta_s": []})
    trial.owner = Mock()
    trial.step = Mock()
    last = 20000 + overshoot
    trial.sample = Mock(
        side_effect=[Decimal(n).scaleb(-9) for n in (0, 10000, 10000, last, last)]
    )
    monkeypatch.setattr(step_native, "time", Mock())
    with pytest.raises(RuntimeError, match="observed"):
        trial.measure(Decimal("0.00001"))
    assert trial.step.call_count == 2
    assert trial.report["end_ns"] == last


@pytest.mark.parametrize(
    "failure", [None, "drift", "closure", "restoration", "changed_copy"]
)
def test_mcp_verdict_and_evidence(project, monkeypatch, failure):
    cfg, src = project
    con = Mock()
    con.target = None

    def opened(path):
        assert Path(path) != src and Path(path).read_bytes() == src.read_bytes()
        con.target = SimpleNamespace(owned=True, project_path=Path(path))
        return dict(
            owned=True, project_verified=True, project_path=path, pid=5, hwnd=10
        )

    con.open_project.side_effect = opened
    con.close.return_value = dict(
        closed=True, pid=5, forced=failure == "closure", detached=False
    )
    monkeypatch.setattr(stepping, "Controller", Mock(return_value=con))
    monkeypatch.setattr(stepping, "_desktop", Mock(return_value=Path("fake.exe")))
    monkeypatch.setattr(stepping, "_offline", Mock())
    monkeypatch.setattr(stepping, "_wait_for_export", Mock())
    monkeypatch.setattr(
        stepping.winapi, "dpi_info", Mock(return_value={"window_dpi": 120})
    )
    menu = SimpleNamespace(command_id=563, enabled=True, label="开始仿真")
    monkeypatch.setattr(stepping.winapi, "list_menu_items", Mock(return_value=[menu]))
    monkeypatch.setattr(step_native, "time", Mock())
    monkeypatch.setattr(step_native.Trial, "owner", Mock())
    monkeypatch.setattr(step_native.Trial, "stop", Mock())
    click = Mock()
    monkeypatch.setattr(step_native.Trial, "step", click)
    values = iter(
        [1000, 101000, 101001 if failure == "drift" else 101000, 201000, 201000]
    )

    def sample(self, label):
        frame = self.folder / (label + ".png")
        frame.write_bytes(label.encode())
        self.report["samples"].append(dict(label=label, sha256=sha256_file(frame)))
        return Decimal(next(values)).scaleb(-9)

    def options(self, label, value=None):
        if label == "change":
            assert value == "100u"
            self.changed = True
        if label == "restore":
            assert value == "50m"
            if failure == "changed_copy":
                self.project.write_bytes(b"altered")
        applied = label == "applied" or (label == "after" and failure == "restoration")
        return {"edits": {"1025": "100u" if applied else "50m"}}

    monkeypatch.setattr(step_native.Trial, "sample", sample)
    monkeypatch.setattr(step_native.Trial, "options", options)
    server = create_server(cfg)

    async def call(name, **kwargs):
        result = await server.call_tool("proteus_" + name, kwargs)
        assert not result.is_error
        return json.loads(result.content[0].text)

    async def scenario():
        params = dict(project_path=src.name, duration_us=100, steps=2)
        preview = await call("step", **params)
        assert preview["preview"] and "job_id" not in preview
        result = await call(
            "step", **params, confirm=True, expected_plan_sha256=preview["plan_sha256"]
        )
        assert result["ok"] == (failure is None), result
        info = result if not failure else result["details"]
        assert info["restored"] == (failure != "restoration")
        assert info["closed"] == (failure != "closure")
        assert info["verified"] == (failure is None)
        if not failure:
            assert info["deltas_ns"] == [100000, 100000]
            assert info["start_ns"] == 1000 and info["end_ns"] == 201000
        status = await call("task_status", job_id=result["job_id"])
        assert status["task"]["state"] == ("failed" if failure else "succeeded")
        assert status["evidence"]["state"] == "current"
        (Path(info["directory"]) / "begin.png").write_bytes(b"changed")
        assert (await call("task_status", job_id=result["job_id"]))["evidence"][
            "state"
        ] == "stale"

    asyncio.run(scenario())
    assert click.call_count == (1 if failure == "drift" else 2)
    con.close.assert_called_once_with(discard_unsaved=True)
    assert src.read_bytes() == b"test fixture"
