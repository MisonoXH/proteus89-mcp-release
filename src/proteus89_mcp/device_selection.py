"""Read-only candidate and package resolution for the internal 1.1 trials."""

from pathlib import Path

from .device_definitions import EXTRACTOR
from .device_index import _digest, _encode


def _key(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("expected a non-empty model, library or package")
    return value.strip().casefold()


def _project_record(catalog, project, model):
    # Only accept an extract_project result from the same inventory. Never
    # transfer a corroborating record between two drawings of the same model.
    identity = {
        "project_sha256": project["project_sha256"],
        "sdf_sha256": project["sdf_sha256"],
        "inventory_sha256": _digest(_encode(catalog.manifest)),
        "extractor": EXTRACTOR,
    }
    if any(project[k] != v for k, v in identity.items()) or project[
        "evidence_id"
    ] != _digest(_encode(identity)):
        return None, "stale_project"
    rows = [r for name, r in project["devices"].items() if _key(name) == model]
    if len(rows) != 1:
        return None, "project_model_ambiguous" if rows else "project_model_missing"
    return rows[0], None


def _project_constraints(catalog, project, key, hits, wanted_package, result):
    record, error = _project_record(catalog, project, key)
    if error:
        return None, None, error
    result["limitations"] = list(record["limitations"])
    if "multi_unit" in record["limitations"]:
        result["unit_groups"] = record["packages"]
    match = record["match"]
    result["project_match"] = match["state"]
    if match["state"] == "legacy_lead":
        result["leads"] = [
            c["model"] for c in match["candidates"] if c["level"] == "legacy_lead"
        ]
        return None, None, "legacy_lead"
    if match["state"] not in ("identical", "corroborated"):
        return None, None, match["state"]
    strong = [
        c
        for c in match["candidates"]
        if c["level"] in ("identical", "corroborated") and not c["package_conflict"]
    ]
    if len(strong) != 1:
        return None, None, "ambiguous"
    hits = [h for h in hits if h["candidate_id"] == strong[0]["candidate_id"]]
    if len(hits) != 1:
        return None, None, "stale_project"
    if "incomplete_or_conflicting_units" in record["limitations"]:
        return None, None, "incomplete_or_conflicting_units"
    if "check_pins" not in record["capabilities"] or (
        project["sdf_sha256"] and "sdf_endpoints" not in record["capabilities"]
    ):
        return None, None, "unverified_pins"
    instances = record["instances"]
    if not instances or len(instances) != record["count"]:
        return None, None, "incomplete_instances"
    observed = {_key(i["package"]) if i["package"] else None for i in instances}
    if len(observed) != 1:
        return None, None, "mixed_packages"
    actual = observed.pop()
    if actual and wanted_package and actual != wanted_package:
        return None, None, "package_conflict"
    return hits, actual or wanted_package, None


def resolve_candidate(
    catalog, model, *, library=None, package=None, candidate_id=None, project=None
):
    """Resolve one exact catalog row and package. Never authorize calibration.

    Pass a fresh catalog and, optionally, extract_project output. The latter
    constrains the request to the definition already present in that project.
    """
    key = _key(model)
    wanted_library = _key(library) if library is not None else None
    wanted_package = _key(package) if package is not None else None
    search = catalog.search(model)
    hits = search["matches"]
    result = {
        "model": model.strip(),
        "write_enabled": False,
        "selection": None,
        "candidates": [{**hit, "library": Path(hit["library"]).name} for hit in hits],
        "limitations": [],
    }

    def stop(state):
        return {**result, "state": state}

    if search["partial"]:
        return stop("partial")
    evidence_id = None
    if project is not None:
        hits, wanted_package, error = _project_constraints(
            catalog, project, key, hits, wanted_package, result
        )
        if error:
            return stop(error)
        evidence_id = project["evidence_id"]

    if not hits:
        return stop("not_found")
    if candidate_id is not None:
        hits = [h for h in hits if h["candidate_id"] == candidate_id]
        if not hits:
            return stop("candidate_mismatch")
    if wanted_library:
        hits = [
            h
            for h in hits
            if wanted_library in (_key(h["library"]), _key(Path(h["library"]).name))
        ]
        if not hits:
            return stop("library_mismatch")
    # A missing IDX cannot break a tie in favor of another library.
    if wanted_package:
        hits = [
            h for h in hits if any(_key(p) == wanted_package for p in h["packages"])
        ]
        if not hits:
            return stop("package_conflict")
    if len(hits) != 1:
        return stop("ambiguous")
    hit = hits[0]
    if hit["index"] != "checked":
        return stop("unchecked_index")
    packages = [
        p for p in hit["packages"] if not wanted_package or _key(p) == wanted_package
    ]
    if not packages or any(_key(p) == "null" for p in packages):
        return stop("package_unknown")
    if len(packages) != 1:
        return stop("package_ambiguous" if wanted_package else "package_required")
    identity = {
        "candidate_id": hit["candidate_id"],
        "package": packages[0],
        "evidence_id": evidence_id,
    }
    result["selection"] = {
        **identity,
        "model": hit["model"],
        "library": Path(hit["library"]).name,
        "selection_id": _digest(_encode(identity)),
    }
    return {**result, "state": "resolved"}
