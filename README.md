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

All ten milestones of the design have a first implementation, the logic is
covered by automated tests, and the add-in is in use in Fusion on macOS.
Windows should work but has not been tried yet. See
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

Everything runs on your own computer, with your own Claude plan and your own
copy of Fusion. Nothing in this repo is tied to anyone else's account or
machine.

You need:

- **Autodesk Fusion** (the desktop app).
- **Claude Code**, signed in with your Claude plan: the terminal app or the
  VS Code extension.
- **[uv](https://docs.astral.sh/uv/)**, which installs the right Python for
  you, and **Git**.

### 1. Get the code

```sh
git clone https://github.com/c376huan/claude-cad-fusion360.git
cd claude-cad-fusion360
uv sync --extra fea
```

The same commands work in PowerShell on Windows.

### 2. Add the add-in to Fusion

1. In Fusion, open **Utilities > Add-Ins** (Shift+S) and the **Add-Ins** tab.
2. Click **+**, then choose the `addin/ClaudeCAD` folder inside your copy.
3. Select **Claude CAD** and click **Run**. Tick **Run on Startup** to load it
   every time Fusion starts.
4. A **Claude CAD** button appears under **Utilities > Add-Ins**. Click it to
   open the panel.

Leave the add-in inside your copy of the repo: it loads its shared code from
`core/`. If you move the folder, remove the add-in from the list and add it
again from the new place.

### 3. Turn on Fusion's own MCP

Claude does the modelling through Autodesk's official Fusion MCP server.

1. In Fusion, open **Preferences > General > API** and turn on the
   **Fusion MCP Server**. It listens on your computer only, at
   `http://127.0.0.1:27182/mcp`, and needs no sign-in.
2. In a terminal inside your copy of the repo, connect Claude Code to it:

   ```sh
   claude mcp add --transport http fusion http://127.0.0.1:27182/mcp
   ```

   This is saved in your own Claude Code settings, not in the repo. If you
   changed the port in Fusion, use your port.

Autodesk's guide:
[Connecting to the Fusion MCP Server](https://help.autodesk.com/cloudhelp/ENU/ADSKMCP-FusionDesktopMcp/files/ADSKMCP_FusionDesktopMcp_connecting_to_the_fusion_mcp_server_html.html).

### 4. Open the repo in Claude Code

Start Claude Code in your copy of the repo (`claude` in a terminal there, or
open the folder in VS Code). It finds the included `.mcp.json` and asks once
to approve the **claude-cad** server: say yes.

To use Claude CAD from another folder instead, register the server once:

```sh
claude mcp add claude-cad -- uv run --directory /path/to/claude-cad-fusion360 --extra fea claude-cad-server
```

### 5. Check it works

1. In Fusion, open a design and the Claude CAD panel. The top of the panel
   should say **Connected to Claude**.
2. In Claude Code, run `/mcp`. Both **claude-cad** and **fusion** should show
   as connected.
3. Ask Claude: "check that Claude CAD is running". It should name the design
   you have open.

Then pick something in your model, write a note in the panel, press **Send
to Claude**, and tell Claude: "check my Claude CAD requests".

### Troubleshooting

- **The panel says "Not connected to Claude", or Claude says the add-in is
  not running.** Run the add-in again: Shift+S, select Claude CAD, **Run**.
- **`fusion` will not connect ("connection refused").** Fusion must be open,
  with the Fusion MCP Server turned on and a design open. If it drops, run
  `/mcp` in Claude Code and reconnect.
- **`claude-cad` fails to start.** Run `uv sync --extra fea` in your copy of
  the repo, then restart Claude Code.
- **Changes do not show after an update, or the button is missing.** Shift+S,
  select Claude CAD, **Stop**, then **Run**.
- **No colours on the model.** Turn **Markups** on at the top of the panel.
- **A different printer.** Pick it in the **Printer** tab. To add one, copy a
  profile in `library/profiles/` and change its values.

### Updating and removing

To update: `git pull` and `uv sync --extra fea` in your copy, then stop and
run the add-in again and restart Claude Code.

To remove: delete Claude CAD from Fusion's Add-Ins list, run
`claude mcp remove fusion` if you no longer want Fusion's MCP in Claude Code,
and delete your copy of the repo. Claude CAD's local data (settings,
calibration, your part measurements) is in `~/Library/Application
Support/ClaudeCAD` on macOS and `%APPDATA%\ClaudeCAD` on Windows. Your notes
are stored inside each Fusion design, so they stay with the design and go
with it if you share the file.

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

- **Tested on macOS only.** Windows should work with the same steps but has
  not been tried; please open an issue if something breaks.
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
