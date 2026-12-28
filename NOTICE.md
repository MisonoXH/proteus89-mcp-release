# Notice and attribution

`proteus89-mcp` is an independent, unofficial project. It is not affiliated
with, endorsed by, or sponsored by Labcenter Electronics Ltd. Proteus is a
trademark of its respective owner. No Labcenter binaries, libraries, device
models, sample projects, or licence material are redistributed in this
repository. A separately licensed installation of Proteus 8 Professional
8.9 SP2 is required.

## Public projects studied during design

The following public repositories (all with MIT licence files at the reviewed
snapshots) were read for architecture and implementation ideas. Their source
files are not vendored here. Copyright in each project remains with its
respective authors.

| Project | Reviewed snapshot | What informed this implementation |
|---|---|---|
| [Drawrain39/proteus-mcp](https://github.com/Drawrain39/proteus-mcp) | `bd2d8bc` (2026-11-18) | Fresh observation tokens, region/pixel coordinate validation, target identity checks, explicit warning that observation does not prove behaviour. Its README reports live testing on Proteus 8.9 SP2. |
| [kudoumakoto6523-design/Proteus_automatic_package](https://github.com/kudoumakoto6523-design/Proteus_automatic_package) (`proteus-automatic-api`) | `7439819` (2026-09-13) | Native ASCII Data Import and SDF compiler workflows, the distinction between format capabilities of 8.13/8.16 and older 8.9 files, and the value of semantic tools over screenshot-only workflows. |
| [mahmoud-elghamry/proteus-mcp](https://github.com/mahmoud-elghamry/proteus-mcp) | `26b8f14` (2026-11-25) | Tool categories, `{ok,error,hint}` responses, single-target sessions, doctor-first design, and the offline `Project` format work. Its engine's explicit CDB v7 / FILEVER 840/847 requirements were a key reason to build a dedicated 8.9 integration instead of reusing that engine. |
| [Fretzzz/proteus-mcp](https://github.com/Fretzzz/proteus-mcp) | `main` (reviewed 2026-12-18) | The 8.13 DSN/CDB record-layout notes and label/wire/component anchor concepts used as the starting point for the 0.2.0 read-only 8.9 parser (`pdsprj_reader.py`). This project revalidated the layout on 8.9 CDB5/FILEVER821 fixtures and adapted the signed-16-bit rotation slot and 8.9 records; its code is not vendored. MIT. |
| [jackmaikr4-sketch/keil-proteus-automation-skill-mcp](https://github.com/jackmaikr4-sketch/keil-proteus-automation-skill-mcp) | `c081442` (2026-12-13) | Allowed-roots policy, screenshot tokens that are invalidated on use, native Win32 control messages for dialogs, separation of low-level input from verified netlist checks. |
| [chen0416ccc-cpu/Proteus-MCP](https://github.com/chen0416ccc-cpu/Proteus-MCP) | `abc1818` (2026-11-17) | The broader EDA MCP workflow (library → schematic → netlist/ERC/BOM → simulation) and its native-bridge approach. That breadth depends heavily on newer-version resources and native bridges; this project deliberately keeps a smaller 8.9-focused surface. |

The exact observations and the boundaries of this review are recorded in
[docs/research.md](docs/research.md).

## Runtime dependencies

The server links to the installed Python packages `mcp` (the official Model
Context Protocol Python SDK), `pywin32`, `Pillow`, and `psutil`. They are
distributed under their own licences. `pytest` is used only for tests.

## No warranty

GUI automation of a proprietary desktop application is inherently
machine-specific. The software is provided under the MIT licence without
warranty. Always work on copies and verify results with native outputs.
