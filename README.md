# Claude CAD

An open-source context layer that lets you direct Claude on CAD work the way a
technical project manager directs an engineer: give a clear brief, let Claude
do the modelling, then review the result.

- A **Fusion add-in** gives you the annotation, highlighting and review UI.
- A local **Claude CAD MCP server** gives Claude the context: what you
  selected, your notes, component dimensions, locks and checks.
- Modelling goes through **Autodesk's official local Fusion MCP**.
- Claude runs on **your own Claude subscription** through Claude Code. The
  add-in and server make no AI or API calls and hold no keys.

Everything runs on your machine. The full design is in
[docs/CLAUDE_CAD_DESIGN.md](docs/CLAUDE_CAD_DESIGN.md).

## Status

Early. Milestone 1 (foundation) is in place:

- add-in skeleton with a basic panel (pin the selection, hover to highlight)
- MCP server with `fusion_status`, `get_selection`, `highlight_entities`,
  `clear_highlight`
- an authenticated local socket between the two

Annotations, lock enforcement, accessories, hardware profiles and review tools
are the next milestones and are not built yet.

## Setup

Requires [uv](https://docs.astral.sh/uv/) and Autodesk Fusion.

```sh
git clone <this repo>
cd <this repo>
uv sync
```

**Add-in:** in Fusion, open **Utilities > Add-Ins**, click **+**, choose the
`addin/ClaudeCAD` folder, then **Run**. A **Claude CAD** button appears in the
Add-Ins panel of the Design workspace.

**MCP server:** open this folder in Claude Code. The included `.mcp.json`
registers the server, and Claude Code asks you to approve it on first use. To
use it from another folder:

```sh
claude mcp add claude-cad -- uv run --directory /path/to/this/repo claude-cad-server
```

Then, with the add-in running, select something in Fusion and ask Claude
"what do I have selected?".

## Layout

```
addin/      Fusion add-in (Python, standard library only)
server/     Claude CAD MCP server
core/       CAD-agnostic code shared by the server and future adapters
analysis/   hand calculations and FEA pipeline (planned)
library/    community accessory library (planned)
docs/       design and protocol notes
tests/
```

## Tests

```sh
uv run pytest
```

The tests run the add-in's bridge against the server's client without Fusion.

## Security

Local only, loopback only, no secrets. See [SECURITY.md](SECURITY.md) for the
details and for how to report a problem.

## License

MIT. See [LICENSE](LICENSE).
