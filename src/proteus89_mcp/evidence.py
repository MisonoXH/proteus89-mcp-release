"""Read-only snapshots of explicitly selected workspace artifacts for task handoff."""

from pathlib import Path

from .project import sha256_file


def snapshot(cfg, paths):
    root = cfg.workspace.resolve()
    files = {}
    for item in paths:
        path = cfg.resolve(item, must_exist=True)
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("evidence must be a regular workspace file")
        name = path.relative_to(root).as_posix()
        if name in files:
            raise ValueError("duplicate evidence file")
        files[name] = sha256_file(path)
    if not files:
        raise ValueError("empty evidence set")
    return files


def check_snapshot(cfg, expected):
    """Compare against a trusted task snapshot. Missing artifacts also invalidate it."""
    if not expected:
        raise ValueError("empty evidence set")
    changed = []
    missing = []
    root = cfg.workspace.resolve()
    for name, digest in expected.items():
        rel = Path(name)
        if rel.anchor or ".." in rel.parts or rel.as_posix() != name or ":" in name:
            raise ValueError("invalid evidence path")
        path = cfg.resolve(rel)
        if path != root / rel:
            raise ValueError("redirected evidence path")
        try:
            if not path.is_file():
                missing.append(name)
            elif sha256_file(path) != digest:
                changed.append(name)
        except FileNotFoundError:
            missing.append(name)
    return dict(
        state="stale" if changed or missing else "current",
        changed=changed,
        missing=missing,
    )
