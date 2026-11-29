# Claude CAD: Design Document

Draft 2 (2026-11-22). Supersedes draft 1, the Onshape OAuth design.

An open-source tool that lets a person direct Claude like a **technical project manager directs an engineer**: give a clear brief with rich context, let Claude do the CAD work, then critique the result with proper review tools.

---

## 1. Core idea

The person (the "TPM") annotates CAD models in plain language. Claude (the "engineer") interprets those annotations, plans, builds, and submits work for review. The tool's job is to give Claude **maximum context** and give the TPM **strong control and review tools**.

Three things a good engineer needs:
1. **A clear brief:** annotations, requests, locks, measurements
2. **Context:** what each part and region is for, real component dimensions, target hardware
3. **Honest review:** comparisons, checks, pinned critique, approval

## 2. Key decisions

| Decision | Choice | Why |
|---|---|---|
| CAD platform | **Autodesk Fusion first**, CAD-agnostic core | Official local Fusion MCP, no metered cloud API, add-in API supports selection, attributes, palettes |
| Onshape | Later adapter (local-first, call-saving) | Annual API limits (2,500/yr EDU/free); MCP calls count, including Onshape's own MCP servers |
| Claude access | **User's own Claude subscription** via Claude Code / Claude Desktop | MCP servers are called *by* Claude, so no API key or credits needed |
| Distribution | Open source, self-run on each user's machine | No hosted service, no shared secrets, no support obligations |
| AI placement | All AI reasoning happens in the Claude session | Add-in/server stay non-AI (free); avoids API billing |
| Workspace | Claude Code session beside Fusion | Embedding Claude inside Fusion would need API credits |

## 3. Architecture

```
┌──────────────────────────┐        ┌──────────────────────────┐
│  Claude Code (side pane) │◀──MCP──▶│  Claude CAD MCP server   │  context layer (local)
│  user's subscription     │        │  annotations, accessories,│
│                          │◀──MCP──▶│  hardware, locks, checks  │
└──────────────────────────┘   │    └────────────┬─────────────┘
                               │                 │ local socket
                               │    ┌────────────▼─────────────┐
                               └───▶│  Autodesk Fusion          │
                     official Fusion │  + Claude CAD add-in      │  UI: annotate, highlight, review
                     MCP (modelling) │  (Python, palettes)       │
                                     └──────────────────────────┘
```

- **Official Autodesk Fusion MCP** (local, enabled in Preferences > General > API): Claude uses it for modelling.
- **Claude CAD add-in** (Python, inside Fusion): annotation UI, highlighting, measuring, attributes storage, rule-based detection, review panel.
- **Claude CAD MCP server** (local): gives Claude the Context Bundle, accessories, hardware profiles, lock enforcement, checks, FEA. Talks to the add-in over a local socket.
- **Core is CAD-agnostic:** Fusion is one adapter. Onshape and build123d adapters can come later.

## 4. Workflow: TPM to engineer

1. **Brief:** the TPM annotates and writes the request.
2. **Plan:** Claude restates its understanding, the dimensions and tolerances it will use, assumptions and questions. For anything that is, or must fit, a real existing object, it first researches published dimensions, interface details and reference images, and shows where every dimension came from. The TPM approves or corrects.
3. **Build:** the work happens on a new version/copy, never on the original.
4. **Review:** the TPM critiques with the review tools (section 10).
5. **Revise:** Claude addresses each open item until closure. Repeated corrections become saved project rules.

## 5. Annotations (TPM input)

- **One neutral colour** for all of the user's annotations. No type dropdown, no categorizing. Plain-language notes like a sticky note.
- **Attach to anything:** faces, edges, bodies, components, features, whole sketches, sketch profiles, individual lines/arcs/points.
- **Works alongside Fusion's native tools:** the annotation palette doesn't block anything, so the user can enter sketches, measure, and edit dimensions normally.
- **Precise measurements:** a built-in measure picks two entities and records the exact distance/angle linked to that geometry.
- **Reference dimensions and parameters:** click an existing sketch dimension or a named parameter and attach a rule ("must stay ≥ 2 mm").
- **Reference geometry for intent:** construction lines, points and planes drawn purely to communicate ("centre on this line", "nothing above this plane").
- **Storage:** Fusion attributes on the geometry, so annotations follow the model.

## 6. Claude's interpretation and the colour system

Claude reads each annotation, extracts its meaning, recolours the geometry and attaches behaviour. **Colour is for Claude's output, to help the TPM understand.**

| Colour | Icon | Meaning | Behaviour |
|---|---|---|---|
| Blue | 🏷 | Label / identity | Part/region name; shown on a flag when clicked |
| Green | 🔗 | Part fits here (interface) | A mating part, from the parts library, + fit class |
| Orange | ✏️ | Change request | Added to the task list |
| Red | ⛔ | Don't touch (locked geometry) | **Enforced** (section 7) |
| Pink, see-through volume | 🚫 | Keep-out zone (space kept empty) | **Enforced** (section 7) |
| Purple | 💡 | Intent / rationale | Context for decisions |
| Yellow | ❓ | Question | Answered before building |
| Grey | 📏 | Fit / tolerance | Applies the printer profile offset |

- **Solid** = confirmed by the TPM. **Dashed, lighter** = suggested by Claude, unconfirmed. **Bright edge** = hovered/selected. **Faded + ✓** = resolved.
- Hovering over a user annotation shows Claude's parse, e.g. "Read as: 🏷 servo pocket · 🔗 MG996R · ⛔ wire-side keepout · 📏 slip fit". Misreads can be corrected individually.
- Every colour has an icon + text label (colour-blind safe). Colours are configurable.

## 7. Locks and keepouts (enforced)

- Two different protections. **Don't touch** freezes material that exists: faces, edges, corners or whole bodies (⛔ red tint). **Keep-out zone** keeps space empty: the space in front of a flat face up to a distance, a hole's bore and the space beyond its open end, the space a body fills, or a typed box (🚫 pink, drawn see-through so it reads as space, not as a part).
- Geometry is picked with Fusion's own clicking (faces, edges, corners), plus a Whole body switch that turns any click into its whole body.
- **Before edits:** the MCP server refuses edits to locked entities. Plans that touch locks require TPM approval.
- **After edits:** locked geometry is compared before/after (positions, sizes, shape). Any change shows as a ⛔ violation in review and blocks acceptance.
- **Indirect changes** (through references/dependencies) are also detected.

## 8. Labeling parts and regions

- **Regions inside one body** (servo pocket, flange, wire channel, horn cutout) get their own cards: role, function, constraints, linked accessory, fit class.
- **Auto-suggestions:**
  - Rule-based first pass in the add-in (free): feature history, hole patterns vs fastener/accessory patterns, pockets matching accessory bodies, bosses, slots, ribs, thin walls, mounting faces.
  - Claude's interpretation on request ("label this part"), with results saved.
- Suggestions shown dashed with a confidence level; the TPM confirms, renames or rejects.
- **Manual grouping:** select faces/features/sketch elements → name the region.

## 9. Hover-to-highlight

- **Panel → model:** hovering over any annotation, region or suggestion highlights its geometry in its colour and dims the rest. Click to select and zoom.
- **Model → panel:** hovering over geometry highlights its entries and shows a tooltip ("Servo pocket · slip fit · MG996R").
- **Claude → model:** when Claude refers to a region, the add-in highlights it. Claude can read the current Fusion selection ("make *this* thicker").

## 10. Review tools (TPM critique)

- Before/after comparison (side by side or overlay with changes highlighted)
- Review comments pinned to geometry: 🔴 Wrong · 🟠 Needs change · 🟡 Question · 🟢 Approved
- Brief checklist: each requirement met / not met / unclear, with Claude's notes
- Automatic checks: fit classes applied, printability vs target printer, keepouts and locks respected, minimum walls, interference
- Decision log: every dimension traceable to the request that caused it
- Approve (merge) or send back (open comments become the next task)

## 11. Rough sketch to refined sketch

1. The TPM draws a quick, unconstrained sketch and tags intent ("rectangle = MG996R pocket", "circle = cable pass-through, 8 mm cable").
2. Claude builds a refined copy: real dimensions + fit tolerances, constraints, parameters, cleanup, then features.
3. Comparison view: the original as a ghost behind the refined version, with every change listed and explained.
4. The original sketch is preserved.

## 12. Accessories tab (component library)

A library of off-the-shelf parts (servos, motors, actuators, bearings, fasteners, sensors, batteries...).

**Each accessory:** 3D reference model, labeled key dimensions, 🔴 keepouts, 🟢 interfaces, specs, source for every value, "used in" links.

**Value sources and trust:**
- 📏 Measured by TPM: **always overrides**
- 📦 Manufacturer CAD (STEP)
- 📄 Datasheet / uploaded document: unconfirmed until approved
- 💬 Mentioned in chat: auto-saved, shown to the TPM for immediate correction

**Four ways to fill an accessory, all ending in the same annotated reference model:**
1. **Upload specs:** datasheets, dimensioned drawings, photos of spec sheets, hand sketches with measurements. Claude extracts values, builds the model, links each value to its source (page/view), shows a drawing-vs-model check, and flags unclear dimensions.
2. **Import STEP**
3. **Enter caliper measurements** in a form; Claude generates the model.
4. **Model it yourself** in Fusion.

**Same tools everywhere:** accessories are modelled, annotated, interpreted, reviewed and approved with exactly the same tools as designs. They're stored as Fusion designs in a dedicated "Accessories" project; the tab is a view of it.

Inserting an accessory into a design brings its interfaces, keepouts and dimensions with it as a reference body.

**Automatic memory:** components and dimensions the user mentions are saved to Accessories for reuse. A community library of common parts can ship with the repo; personal measurements stay local.

## 13. Hardware / fabrication profiles

Each project or part has a fabrication target, e.g.:

```
Bambu Lab A1 Mini · 0.4 mm nozzle · PLA
  build volume: 180 × 180 × 180 mm
  fit offsets (placeholders until calibrated):
    clearance +0.20 · slip +0.15 · press −0.05 · heat-set insert per manufacturer
  min wall 1.2 mm · max overhang ~45–50° · elephant-foot compensation
```

- Every dimensioned interface gets a **fit class**; offsets come from the profile, never guessed.
- **Calibration print:** a coupon of holes/pegs/slots. Measured results replace the placeholders.
- **Fit feedback:** "too tight" after a print adjusts that fit class.
- Printability checks: build volume, orientation, overhangs, walls.
- Multiple profiles: other printers, CNC, laser; switch per part.

## 14. Structural analysis

1. **Hand calculations** (fast): beam bending/deflection, bolt shear/pull-out, insert loads, boss stress, with assumptions shown.
2. **Local FEA** (free, unlimited): STEP export → open-source mesher/solver (e.g. gmsh + CalculiX) → stress/deflection colour map on the model.
3. **Fusion Simulation** (to verify): depends on license, local vs cloud credits, and MCP access.

- Loads and supports come from annotations ("servo pulls here ~11 kg·cm", "bolts to frame here", "dropped on this corner") and accessory specs.
- Per-project required safety factors.
- **3D-print caveat:** anisotropic strength (layer direction), infill/walls, variable material data. Use conservative values, include print orientation, flag cross-layer loads. Results guide design; physical testing confirms. Test results are logged.

## 15. Claude subscription model

- MCP servers are called *by* Claude, so usage counts against the user's **Claude subscription**, with no API key.
- **Rule:** no AI calls from the add-in or server. Smart work happens in the Claude session; non-AI work (detection, highlighting, measuring, checks, FEA, storage) runs locally for free.
- Results of Claude's interpretation are saved to avoid recomputing (saves subscription usage).
- Each open-source user uses their own Claude account.

## 16. Fusion ↔ Claude integration

- Claude Code session docked beside Fusion.
- "Ask Claude" buttons in the add-in panel (Label this part, Check annotations, Review changes) prepare the request for the Claude session.
- Two-way highlighting and selection awareness (section 9).
- Status display in the panel ("Building revision 2…", "3 review items open").

## 17. Security

- Local only: no hosted server, no OAuth, no client secrets for Fusion's local MCP.
- No secrets in the repo (see CLAUDE.md push rules).
- Treat file contents, imported documents and part names as untrusted data.
- Any future cloud adapters (Onshape, Fusion Data/Compute MCP) keep secrets in the OS keychain.

## 18. Storage

| Data | Location |
|---|---|
| Annotations, regions, locks | Fusion attributes on geometry |
| Claude interpretations | Attributes + local cache |
| Accessories | Fusion "Accessories" project + local metadata |
| Hardware profiles, project rules, decision log | Local files (per user / per project) |
| Community accessory library | Repo (`library/`) |

## 19. Repo layout (planned)

```
claude-cad/
  addin/         # Fusion add-in (Python): annotation UI, palettes, highlighting, attributes
  server/        # Claude CAD MCP server: context bundle, accessories, locks, checks
  core/          # CAD-agnostic models: annotations, regions, accessories, profiles
  analysis/      # hand calcs, FEA pipeline
  library/       # community accessories (datasheet-based)
  docs/
  CLAUDE.md · SECURITY.md · LICENSE (MIT)
```

## 20. Milestones

1. **Foundation:** Fusion add-in skeleton + MCP server + local socket; Claude reads the current selection; hover-highlight from a basic panel.
2. **Annotations:** single-colour notes on any entity, measure tool, dimension/parameter references, attribute storage.
3. **Interpretation + colours:** Claude parses notes, colours geometry, hover shows the parse; **lock enforcement**.
4. **Accessories:** tab, the four input methods, auto-save from chat, insert as reference body.
5. **Hardware profiles:** A1 Mini profile, fit classes, calibration coupon, printability checks.
6. **Labeling:** rule-based region detection + Claude suggestions + manual grouping.
7. **Review tools:** before/after comparison, review comments, checklist, decision log, approve/send back.
8. **Rough sketch → refined sketch.**
9. **Structural analysis:** hand calcs, then local FEA.
10. **Adapters:** Onshape (local-first), build123d.

## 21. Open questions to verify

- Does Fusion's local MCP have any usage limits? What does it expose (selection, attributes, timeline)?
- Fusion license (education/personal): add-in, MCP and Simulation availability and limits.
- How the add-in and the official Fusion MCP coexist (threading, document locking).
- Whether background Claude Code use from an add-in fits subscription terms (currently not planned).
- Existing open-source Fusion MCP projects to reuse (check licenses).
