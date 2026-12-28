"""Command line entry point: stdio MCP server by default, plus local diagnostics."""

from __future__ import annotations

import argparse
import json
import sys

from . import __version__
from .config import ConfigurationError, Settings
from .controller import Controller, ControllerError
from .diagnostics import diagnose


def _print_json(value) -> None:
    text = json.dumps(value, ensure_ascii=False, indent=2)
    sys.stdout.buffer.write(text.encode("utf-8", errors="replace") + b"\n")
    sys.stdout.buffer.flush()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="proteus89-mcp",
        description="Unofficial Proteus 8.9 SP2 MCP server. With no command it serves MCP over stdio.",
    )
    parser.add_argument("--version", action="version", version=f"proteus89-mcp {__version__}")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="run the MCP server over stdio (the default)")
    sub.add_parser("doctor", help="check install, dependencies, allowed roots and desktop")
    sub.add_parser("status", help="print local server/target status without starting MCP")
    netlist = sub.add_parser("parse-netlist", help="parse an exported 8.9 SDF text file offline")
    netlist.add_argument("netlist")
    netlist.add_argument("--compact", action="store_true")
    project = sub.add_parser("project-info", help="inspect a .pdsprj ZIP container read-only")
    project.add_argument("project")
    return parser


def main(argv: list[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    command = args.command or "serve"
    try:
        settings = Settings.from_env()
        if command == "serve":
            from .server import create_server

            create_server(settings).run(transport="stdio")
            return
        if command == "doctor":
            report = diagnose(settings)
            _print_json(report)
            raise SystemExit(0 if report["ok"] else 1)
        controller = Controller(settings)
        if command == "status":
            _print_json(controller.status())
            return
        if command == "parse-netlist":
            _print_json(controller.read_netlist(args.netlist, include_details=not args.compact))
            return
        if command == "project-info":
            _print_json(controller.project_info(args.project))
            return
    except SystemExit:
        raise
    except (ConfigurationError, ControllerError) as exc:
        print(f"proteus89-mcp: {exc}", file=sys.stderr)
        if getattr(exc, "hint", None):
            print(f"hint: {exc.hint}", file=sys.stderr)
        raise SystemExit(2) from exc
    except KeyboardInterrupt:
        return


if __name__ == "__main__":
    main()
