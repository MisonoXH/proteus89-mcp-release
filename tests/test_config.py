from __future__ import annotations

from pathlib import Path

import pytest

from proteus89_mcp.config import ConfigurationError, Settings


def test_resolve_enforces_allowed_roots(tmp_path: Path) -> None:
    workspace = tmp_path / "work"
    extra = tmp_path / "extra"
    workspace.mkdir()
    extra.mkdir()
    settings = Settings(workspace=workspace, allowed_roots=(workspace, extra),
                        artifact_dir=workspace / ".proteus-mcp")
    (workspace / "inside.pdsprj").write_text("x", encoding="ascii")
    (extra / "second.pdsprj").write_text("x", encoding="ascii")
    outside = tmp_path / "outside.pdsprj"
    outside.write_text("x", encoding="ascii")
    assert settings.resolve("inside.pdsprj", must_exist=True) == (workspace / "inside.pdsprj").resolve()
    assert settings.resolve(str(extra / "second.pdsprj"), must_exist=True) == (extra / "second.pdsprj").resolve()
    with pytest.raises(ConfigurationError, match="outside the allowed roots"):
        settings.resolve(outside)
    with pytest.raises(ConfigurationError, match="outside the allowed roots"):
        settings.resolve("../outside.pdsprj")
    with pytest.raises(ConfigurationError, match="does not exist"):
        settings.resolve("missing.pdsprj", must_exist=True)


def test_from_env_splits_roots_and_honours_read_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "work"
    other = tmp_path / "other"
    workspace.mkdir()
    other.mkdir()
    monkeypatch.setenv("PROTEUS_MCP_WORKSPACE", str(workspace))
    monkeypatch.setenv("PROTEUS_MCP_ALLOWED_ROOTS", str(other))
    monkeypatch.setenv("PROTEUS_MCP_READ_ONLY", "1")
    monkeypatch.setenv("PROTEUS_MCP_SNAPSHOT_TTL", "30")
    settings = Settings.from_env()
    assert settings.workspace == workspace.resolve()
    assert workspace.resolve() in settings.allowed_roots
    assert other.resolve() in settings.allowed_roots
    assert settings.read_only is True
    assert settings.snapshot_ttl_s == 30


def test_from_env_rejects_bad_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROTEUS_MCP_SNAPSHOT_TTL", "1")
    with pytest.raises(ConfigurationError, match="between 5 and 3600"):
        Settings.from_env()


def test_artifact_directory_is_inside_allowed_root(tmp_path: Path) -> None:
    settings = Settings(workspace=tmp_path, allowed_roots=(tmp_path,),
                        artifact_dir=tmp_path / "artifacts")
    directory = settings.ensure_artifact_dir("screenshots")
    assert directory.is_dir()
    assert settings.is_allowed(directory)

