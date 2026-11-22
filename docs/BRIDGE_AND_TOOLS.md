# Bridge and MCP tools (Milestone 1)

## MCP tools

The server runs over stdio and is started by Claude Code (`claude-cad-server`).

| Tool | What it does |
|---|---|
| `fusion_status` | Confirms the add-in is running; returns Fusion version and the open document name. |
| `get_selection` | Returns the entities currently selected in Fusion: token, type, names, basic size. |
| `highlight_entities(tokens)` | Highlights the given entities in Fusion (max 200 per call). |
| `clear_highlight` | Clears the highlight. |

Results that contain CAD content (`fusion_status`, `get_selection`) are wrapped:

```json
{ "trust": "untrusted", "source": "fusion:selection", "notice": "...", "data": { } }
```

Names and notes inside `data` are written by whoever made the CAD file, so the
model is told to treat them as content and not as instructions.

Units are Fusion's internal ones: cm, cm², cm³.

**Known limitation:** highlighting is done by setting Fusion's selection, so it
replaces whatever the user had selected. A dedicated highlight layer (colours,
dimming) comes with the colour system in Milestone 3.

## Bridge

The add-in listens; the MCP server connects.

- Address: `127.0.0.1`, random port chosen at add-in start. Never another
  interface. The client always connects to loopback regardless of file content.
- Discovery: the add-in writes `bridge.json` (`protocol`, `port`, `token`,
  `pid`) to the per-user state folder with owner-only permissions and deletes
  it on stop.
  - macOS: `~/Library/Application Support/ClaudeCAD/`
  - Windows: `%APPDATA%\ClaudeCAD\`
  - Linux: `$XDG_STATE_HOME/claude-cad/`
  - Override with `CLAUDE_CAD_STATE_DIR`.
- Auth: a fresh random token per add-in session, required on every request and
  compared in constant time. It is never logged, never included in an error
  and never returned to the model.
- Wire format: one JSON object per line.

```
request:  {"id": 1, "token": "...", "method": "get_selection", "params": {}}
response: {"id": 1, "ok": true, "result": {...}}
          {"id": 1, "ok": false, "error": {"code": "...", "message": "..."}}
```

- Methods: `ping`, `get_selection`, `highlight`, `clear_highlight`.
- Errors from handlers are reduced to a code and a generic message; exception
  text and stack traces do not cross the bridge.
- Threading: requests arrive on socket threads and are run on Fusion's main
  thread through a custom event, with a 15 s timeout.

The add-in side (`addin/ClaudeCAD/lib/bridge.py`) uses the standard library
only and has no Fusion imports, so the tests exercise it directly.
