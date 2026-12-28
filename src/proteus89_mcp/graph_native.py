"""Guarded native export for disposable project copies."""

import time

from . import winapi as ui
from .config import Settings
from .controller import Controller, ControllerError
from .recovery import inspect_failure
from .simlog import check_failure
from .writer import writer


def _offline() -> None:
    if Controller._open_proteus_processes():
        raise RuntimeError(
            "live_session present, dirty state unknown, refusing offline edit"
        )


def _wait_for_export(controller: Controller, timeout: float = 8.0) -> None:
    """A newly opened PDS window can precede the Debug menu becoming available."""
    deadline = time.monotonic() + timeout
    while True:
        state = controller.simulation_status()["state"]
        if state in {"idle", "ready"}:
            return
        if state != "unknown" or time.monotonic() >= deadline:
            raise RuntimeError(f"native export not ready: {state}")
        time.sleep(0.15)


def graph_entry(entries, titles, number):
    """Bind a measured Graph submenu row by ordinal AND full caption."""
    if type(number) != int or not 1 <= number <= len(titles):
        raise ValueError("invalid chart index")
    groups = [e.path.rsplit("/", 1)[0] for e in entries if e.command_id == 83]
    if len(groups) != 1:
        raise RuntimeError("ambiguous native Graph menu")
    group = groups[0] + "/"
    rows = [
        e
        for e in entries
        if e.path.startswith(group) and e.label.partition(". ")[0].isdigit()
    ]
    wanted = [f"{i}. {t}" for i, t in enumerate(titles, 1)]
    if [e.label for e in rows] != wanted:
        raise RuntimeError("native graph list differs from project")
    chosen = rows[number - 1]
    if (
        not chosen.enabled
        or sum(e.command_id == chosen.command_id for e in entries) != 1
        or chosen.command_id != 95 + (number - 1) * 4096
    ):
        raise RuntimeError("disabled or ambiguous graph command")
    return chosen


def _select(con, target, selection):
    titles, number = selection
    if not ui.refresh_graph_menu(target.hwnd):
        raise RuntimeError("cannot refresh graph list")
    chosen = graph_entry(ui.list_menu_items(target.hwnd), titles, number)
    title = titles[number - 1]
    if not title:
        raise ValueError("a native graph tab title is required")
    if not con.menu(chosen.command_id, wait_seconds=0.45)["dispatched"]:
        raise RuntimeError("graph selection not dispatched")
    con._require_unblocked_main()
    # The maximized graph tab has no interactive Debug menu. Require idle
    # before selection and positively identify this same owned tab thereafter.
    if not ui.wait_until(
        lambda: ui.get_window_text(target.hwnd).endswith(" - " + title), 3
    ):
        raise RuntimeError("native graph tab did not activate")
    return ui.get_window_text(target.hwnd)


GRAPH_LABELS = {
    ("仿真图表", "输出图表数据..."): "zh",
    ("Simulate Graph", "Export Graph Data..."): "en",
}


def graph_language(entries, command):
    """Only allow a unique matching pair under the same native submenu."""
    pair = []
    for cid in (83, 86):
        matches = [e for e in entries if e.command_id == cid]
        if len(matches) != 1 or (cid == command and not matches[0].enabled):
            raise RuntimeError(f"missing, ambiguous or disabled graph command {cid}")
        pair.append(matches[0])
    groups = {e.path.rpartition("/")[0] for e in pair}
    lang = GRAPH_LABELS.get(tuple(e.label for e in pair))
    if command not in (83, 86) or not lang or len(groups) != 1 or "" in groups:
        raise RuntimeError("unknown or inconsistent native Graph menu")
    return lang


def _export(con, job, selection=None):
    target = con._assert_write_access()
    con._require_unblocked_main()
    if (
        not target.owned
        or not target.project_verified
        or target.project_path.parent != job
    ):
        raise RuntimeError("unverified graph project")
    if con.simulation_status()["state"] not in {"ready", "idle"}:
        raise RuntimeError("interactive simulation is active or unknown")
    tab = _select(con, target, selection) if selection else None
    output = con.settings.resolve(job / "wave.txt")
    if output.exists() or output.parent != job:
        raise FileExistsError(output)
    previous = {d.hwnd for d in ui.list_dialogs(target.pid)}
    language = None
    for command in (83, 86):
        if command == 86:
            # A newly drawn chart has no cached results. Refresh the graph
            # popup after simulation before querying the export enable flag.
            def export_ready():
                check_failure(con, target, job, previous)
                return ui.refresh_graph_menu(target.hwnd) and any(
                    e.enabled for e in ui.find_menu_command(target.hwnd, command)
                )

            long_run = any(job.glob("*.hex"))
            ui.wait_until(
                export_ready, 120 if long_run else 4, 0.35 if long_run else 0.08
            )
        current = graph_language(ui.list_menu_items(target.hwnd), command)
        if language and current != language:
            raise RuntimeError("Graph menu language changed during export")
        language = current
        if tab and (ui.get_window_text(target.hwnd) != tab or con.target is not target):
            raise RuntimeError("selected graph changed before native export")
        if command == 86:
            previous = {d.hwnd for d in ui.list_dialogs(target.pid)}
        if not con.menu(command, wait_seconds=1.2 if command == 83 else 0.2)[
            "dispatched"
        ]:
            raise RuntimeError("graph command not dispatched")
        if command == 83:
            check_failure(con, target, job, previous)
            con._require_unblocked_main()
    dialog = con._wait_new_dialog(
        timeout=5,
        exclude=previous,
        predicate=lambda d: (
            d.title == "Graph Data" and ui.find_file_dialog_edit(d.hwnd) is not None
        ),
    )
    if not dialog or output.exists():
        raise RuntimeError("expected a fresh Graph Data file dialog")
    con._fill_file_dialog(dialog.hwnd, output)
    if not con._wait_dialog_gone(dialog.hwnd):
        raise RuntimeError("graph save not confirmed")
    time.sleep(0.25)
    con._require_unblocked_main()
    if tab and ui.get_window_text(target.hwnd) != tab:
        raise RuntimeError("selected graph changed during export")
    return tab


@writer()
def native(job, cfg, resave, *, net_only=False, preflight=None, selection=None):
    project = job / "Circuit.pdsprj"
    con = Controller(
        Settings(
            workspace=job,
            allowed_roots=(job,),
            artifact_dir=job / "artifacts",
            executable=cfg.executable,
        )
    )
    primary = None
    try:
        info = con.open_project(str(project))
        if not info["owned"] or not info["project_verified"]:
            raise RuntimeError("project binding failed")
        _wait_for_export(con)
        if resave:
            if not con.save()["changed"]:
                raise RuntimeError("native save not confirmed")
            _wait_for_export(con)
        con.export_netlist(str(job / "native.SDF"), direct_file=True)
        if preflight is not None:
            preflight(job / "native.SDF")
        if net_only:
            return info["pid"]
        try:
            tab = _export(con, job, selection)
            if tab:
                (job / "selected.txt").write_text(tab, encoding="utf8")
        except Exception:
            try:
                con.screenshot("main", str(job / "graph.png"))
            except Exception:
                pass  # A screenshot error must not hide the original log.
            raise
        else:
            con.screenshot("main", str(job / "graph.png"))
    except Exception as exc:
        primary = exc if isinstance(exc, ControllerError) else ControllerError(
            str(exc), hint="Inspect the failed native copy before retrying."
        )
        primary.details = dict(primary.details or {}, native_job=str(job),
                               native_desktop=inspect_failure(con))
        if primary is exc:
            raise
        raise primary from exc
    finally:
        try:
            if con.target and not con.close(discard_unsaved=True)["closed"]:
                raise RuntimeError("cannot close test copy")
            _offline()
        except Exception as cleanup:
            if primary is None:
                raise
            primary.details["cleanup_error"] = str(cleanup)
    return info["pid"]
