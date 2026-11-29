# Claude CAD

An open-source context layer that lets you direct Claude on CAD work the way a
technical project manager (TPM) directs an engineer: give a clear brief, let
Claude do the modelling, then review the result with proper tools.

- A **Fusion add-in** gives you the panel, with four tabs: Annotate, Parts,
  Printer and Check.
- A local **Claude CAD MCP server** gives Claude the context and enforces the
  rules: what you selected, your notes, component dimensions, locks, fits.
- Modelling goes through **Autodesk's official local Fusion MCP**.
- Claude runs on **your own Claude subscription** through Claude Code. The
  add-in and server make no AI or API calls and hold no keys.

Everything runs on your machine. The full design is in
[docs/CLAUDE_CAD_DESIGN.md](docs/CLAUDE_CAD_DESIGN.md), and the tools and
internals are described in [docs/TOOLS.md](docs/TOOLS.md).

## Status: prototype

All ten milestones of the design have a first implementation. The logic
(rules, checks, analysis, server tools, panel) is covered by automated tests.
**The Fusion-specific code has not yet been run inside Fusion**, so expect to
find and fix API-level problems there first. See
[Known limits](#known-limits).

## How it works

1. **Brief.** Pick geometry in Fusion (faces, edges, corners or whole
   bodies) and write notes in plain words. All your notes are one neutral
   colour. Mark geometry that must stay exactly as it is as **Don't touch**,
   and space that must stay empty as a **keep-out zone**. The **Markups**
   switch shows everything colour coded on the model, or the plain model.
2. **Plan.** Claude reads the brief, colours each note by how it read it
   (name, part fits here, change request, lock, intent, question, fit) and
   tells you its plan. You confirm or correct each reading in the panel.
   Notes not yet done wait in the request queue; done ones move to its
   history. Click anything you named and its name shows on a flag.
3. **Build.** Claude makes a working copy and edits only that. Locked geometry
   is refused before an edit and verified after it.
4. **Review.** You get a before/after comparison, automatic checks, a
   checklist against the brief and a decision log. Pin comments to geometry.
5. **Revise.** Approve, or send it back: open comments become the next task.

## Setup

Requires [uv](https://docs.astral.sh/uv/), Autodesk Fusion and Claude Code.

```sh
git clone <this repo>
cd <this repo>
uv sync --extra fea        # add --extra build123d for the build123d adapter
```

**Add-in:** in Fusion, open **Utilities > Add-Ins**, click **+**, choose this
repo's `addin/ClaudeCAD` folder, then **Run**. A **Claude CAD** button appears
in the Add-Ins panel of the Design workspace and opens the panel. Keep the
add-in inside the repo folder: it loads the shared code from `core/`.

**Fusion's own MCP (for modelling):** enable it in Fusion under
**Preferences > General > API** and add it to Claude Code as Autodesk
describes.

**Claude CAD MCP server:** open this folder in Claude Code. The included
`.mcp.json` registers the server; Claude Code asks you to approve it once. To
use it from another folder:

```sh
claude mcp add claude-cad -- uv run --directory /path/to/this/repo --extra fea claude-cad-server
```

Then, with the add-in running, write a note in the panel and tell Claude:
"read the Claude CAD brief and tell me your plan".

## What is in the box

| Area | What you get |
|---|---|
| Notes | Plain-language notes on any geometry, a measure tool, rules on parameters |
| Interpretation | Claude's reading shown per note with colour, icon and label; confirm, correct or reject |
| Locks and keepouts | Refused before edits, verified after, indirect changes caught, approval needed to override |
| Regions | Rule-based detection (holes, patterns, pockets, bosses, slots, thin walls), Claude suggestions, manual grouping |
| Parts library | Values with their sources; your measurement always wins; 3D view with labelled dimensions; insert as a reference body with keepouts |
| Hardware profile | Fit classes with offsets from the profile, calibration from a measured hole, printability checks |
| Review | Before/after comparison, checks, checklist, pinned comments, decision log, approve or send back |
| Sketches | Rough sketch preserved (locked), refined copy linked with every change explained |
| Analysis | Hand calculations with assumptions shown; local FEA with a built-in solver |
| Adapters | Fusion; build123d (headless, STEP or script); Onshape not implemented |

## Layout

```
addin/      Fusion add-in: panel UI and the Fusion adapter
server/     Claude CAD MCP server (the tools Claude calls)
core/       CAD-agnostic rules shared by the panel and the server
analysis/   hand calculations and the FEA pipeline
library/    community parts and hardware profiles (public datasheet values)
docs/       design and reference
tests/
```

## Tests

```sh
uv run --all-extras pytest
```

The tests run the real bridge, server tools and rules against an in-memory
model and against build123d geometry. The FEA solver is checked against beam
theory.

## Known limits

- **Not yet run in Fusion.** Attribute storage, working copies (Save As),
  coloured overlays, interference and the stress map all use Fusion API calls
  that are written from the documentation and untested.
- **Locks depend on Claude following the workflow.** Modelling goes through
  Autodesk's MCP, which this project cannot intercept. A plan that touches a
  lock is refused, and any change to locked geometry is detected afterwards
  and blocks approval, but the edit itself is not physically prevented.
- **Approve does not merge.** Approving marks the working copy as accepted;
  it does not overwrite your original document.
- **Highlighting is drawn over the model** and leaves your selection alone.
  "Suggested" shows as lighter colour rather than dashed outlines. The
  model-to-panel link follows selection, not mouse hover.
- **Keep-out zones are fixed in space** once made, and are taken from flat
  faces, holes, bodies or typed boxes. Other curved faces are not supported:
  pick a flat face or hole next to the space, or a body that fills it.
- **Comparison is a list** of changed bodies and faces with highlighting, not
  a ghosted overlay of the original.
- **Accessory keepouts are boxes** in model coordinates and do not follow a
  reference body that is moved after it is inserted.
- **Wall and overhang checks cover flat faces only.** Curved walls are not
  measured.
- **FEA is linear, isotropic and static**, on one body. Printed parts are
  anisotropic; treat results as guidance and confirm with a test.
- **Assemblies:** bodies are read in their own component's coordinates.
- **Onshape adapter:** not implemented (metered API; see the design doc).

## Security

Local only, loopback only, no secrets. See [SECURITY.md](SECURITY.md).

## License

MIT. See [LICENSE](LICENSE).
