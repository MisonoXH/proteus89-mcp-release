"""Offline reference checks with actionable endpoint and component differences."""

from .controller import ControllerError
from .evidence import check_snapshot, snapshot
from .pdsprj_reader import read_circuit_ir
from .sdf import read_sdf_file
from .validation import validate_circuit


def explain(check):
    diff = check["comparison"]
    affected = set(diff["missing"] + diff["extra"])
    affected.update(row["pin"] for row in diff["changed"])
    nets = {}
    for side in ("expected", "actual"):
        nets[side] = [
            dict(index=i, **net)
            for i, net in enumerate(diff[side + "_nets"])
            if affected.intersection(net["pins"])
        ]
    suggestions = []
    for issue in check["issues"]:
        code = issue["code"]
        if code == "changed_part":
            suggestions.append(
                f"Restore {issue['reference']} to {' '.join(issue['expected'])}."
            )
        elif code == "missing_part":
            suggestions.append(
                f"Restore missing component {issue['reference']} before reconnecting its pins."
            )
        elif code == "extra_part":
            suggestions.append(
                f"Check unplanned component {issue['reference']} against the reference."
            )
        elif code == "short":
            suggestions.append(
                "Separate the merged nets at " + ", ".join(issue["pins"]) + "."
            )
        elif code == "power_conflict":
            suggestions.append(
                "Isolate the supply from ground before running simulation."
            )
    for net in nets["expected"]:
        if len(net["pins"]) >= 2:
            suggestions.append("Restore shared net for " + ", ".join(net["pins"]) + ".")
        if net["terminals"]:
            suggestions.append(f"Check terminals {net['terminals']} on {net['name']}.")
    return dict(
        issues=check["issues"],
        missing=diff["missing"],
        extra=diff["extra"],
        changed=diff["changed"],
        nets=nets,
        suggestions=list(dict.fromkeys(suggestions))
        or ["Inspect the reported pins and their types against the reference."],
    )


def verify(cfg, project_path, expected_sdf, actual_sdf=None):
    project = cfg.resolve(project_path, must_exist=True)
    reference = cfg.resolve(expected_sdf, must_exist=True)
    native = cfg.resolve(actual_sdf, must_exist=True) if actual_sdf else None
    paths = {project, reference}
    if native:
        paths.add(native)
    files = snapshot(cfg, sorted(paths))
    ir = read_circuit_ir(project)
    expected = read_sdf_file(reference)
    check = validate_circuit(ir, expected)
    if native:
        actual = read_sdf_file(native)
        if not validate_circuit(ir, actual)["comparison"]["matches"]:
            raise ControllerError(
                "Actual SDF does not describe this project",
                hint="Export the candidate's own whole-design SDF and check the project hash.",
                details=dict(stage="evidence", project_sha256=ir.project_hash),
            )
    if (
        check_snapshot(cfg, files)["state"] != "current"
        or files[project.relative_to(cfg.workspace).as_posix()] != ir.project_hash
        or files[reference.relative_to(cfg.workspace).as_posix()]
        != expected.source_sha256
        or (
            native
            and files[native.relative_to(cfg.workspace).as_posix()]
            != actual.source_sha256
        )
    ):
        raise ValueError("Circuit evidence changed during comparison")
    summary = dict(
        project_sha256=ir.project_hash,
        expected_sha256=expected.source_sha256,
        actual_sha256=actual.source_sha256 if native else None,
        counts=check["counts"],
        source="offline",
        erc_executed=False,
        launched_proteus=False,
    )
    if not check["verified"]:
        delta = explain(check)
        raise ControllerError(
            "Circuit differs from reference or failed static checks",
            hint=delta["suggestions"][0],
            details=dict(stage="netlist", files=files, **summary, **delta),
        )
    return dict(verified=True, **summary, _files=files)
