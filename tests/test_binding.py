from __future__ import annotations

from pathlib import Path

from proteus89_mcp.controller import (
    _title_project_stem,
    discover_project_path_for_title,
)


def test_title_stem_extraction() -> None:
    assert _title_project_stem("RunningLight51 - Proteus 8 Professional - 原理图绘制") == "RunningLight51"
    assert _title_project_stem("*555 copy - Proteus 8 Professional") == "555 copy"
    assert _title_project_stem("UNTITLED - Proteus 8 Professional - 主页") == "UNTITLED"
    assert _title_project_stem("No document title") is None


def test_discover_prefers_matching_mru_entry(tmp_path: Path) -> None:
    allowed = tmp_path / "work"
    allowed.mkdir()
    new = allowed / "RunningLight51.pdsprj"
    new.write_text("x", encoding="ascii")
    other = allowed / "555.pdsprj"
    other.write_text("x", encoding="ascii")
    title = "RunningLight51 - Proteus 8 Professional - 原理图绘制"
    found, source = discover_project_path_for_title(
        title, allowed_roots=(allowed,), mru_paths=[other, new],
    )
    assert found == new.resolve()
    assert source == "mru"


def test_discover_falls_back_to_previous_directory(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    near = tmp_path / "seed"
    allowed.mkdir()
    near.mkdir()
    new = near / "RunningLight51.pdsprj"
    new.write_text("x", encoding="ascii")
    found, source = discover_project_path_for_title(
        "RunningLight51 - Proteus 8 Professional", near_dir=near,
        allowed_roots=(allowed,), mru_paths=[],
    )
    assert found == new.resolve()
    assert source == "previous_directory"


def test_discover_falls_back_to_unique_allowed_root_scan(tmp_path: Path) -> None:
    allowed = tmp_path / "work"
    nested = allowed / "sub"
    nested.mkdir(parents=True)
    new = nested / "RunningLight51.pdsprj"
    new.write_text("x", encoding="ascii")
    (allowed / "Unrelated.pdsprj").write_text("x", encoding="ascii")
    found, source = discover_project_path_for_title(
        "RunningLight51 - Proteus 8 Professional", allowed_roots=(allowed,),
        mru_paths=[],
    )
    assert found == new.resolve()
    assert source == "allowed_root_scan"


def test_discover_refuses_ambiguous_stem(tmp_path: Path) -> None:
    allowed = tmp_path / "work"
    (allowed / "a").mkdir(parents=True)
    (allowed / "b").mkdir(parents=True)
    first = allowed / "a" / "Same.pdsprj"
    second = allowed / "b" / "Same.pdsprj"
    first.write_text("x", encoding="ascii")
    second.write_text("x", encoding="ascii")
    found, source = discover_project_path_for_title(
        "Same - Proteus 8 Professional", allowed_roots=(allowed,), mru_paths=[],
    )
    assert found is None and source is None


def test_discover_ignores_untitled_and_missing(tmp_path: Path) -> None:
    assert discover_project_path_for_title(
        "UNTITLED - Proteus 8 Professional - 主页", allowed_roots=(tmp_path,), mru_paths=[],
    ) == (None, None)
    assert discover_project_path_for_title(
        "SomeNewName - Proteus 8 Professional", allowed_roots=(tmp_path,), mru_paths=[],
    ) == (None, None)


def test_discover_requires_existing_file(tmp_path: Path) -> None:
    missing = tmp_path / "Gone.pdsprj"
    found, source = discover_project_path_for_title(
        "Gone - Proteus 8 Professional", allowed_roots=(tmp_path,), mru_paths=[missing],
    )
    assert found is None and source is None

