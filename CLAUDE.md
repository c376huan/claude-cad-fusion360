# CLAUDE.md: Claude CAD (Fusion add-in + MCP context layer)

Instructions for Claude when working in this repository. This is a **public, open-source repo**. Treat every commit as if the whole internet will read it, forever.

## Project summary

An open-source context layer that lets a user direct Claude like a technical project manager directs an engineer. A Fusion add-in provides annotation, highlighting, labeling and review UI. A local Claude CAD MCP server gives Claude the context (annotations, accessories, hardware profiles, locks, checks). Modelling goes through Autodesk's official local Fusion MCP. Claude runs on the user's own subscription via Claude Code. The core is CAD-agnostic (Onshape/build123d adapters later). See `docs/CLAUDE_CAD_DESIGN.md`.

Stack: Python (Fusion add-in + MCP server, official MCP SDK). Local only.

Hard rules from the design:
- No AI/API calls from the add-in or server; all AI reasoning happens in the user's Claude session.
- Locked/keepout geometry must be enforced before and verified after every edit.
- Measured accessory values override all other sources.

---

## RULE 1: Nothing sensitive is ever committed or pushed

The owner pushes through Claude instead of using the terminal. Claude is responsible for running the full pre-push check below **every time** it commits or pushes, with no exceptions, even if asked to "just push quickly".

### Never commit
- `.env`, `.env.*` (only `.env.example` with **blank values** is allowed)
- OAuth client IDs or secrets, access or refresh tokens, API keys, session or encryption keys, passwords
- Database files (`*.db`, `*.sqlite`, `data/`), token stores, caches
- Logs (`*.log`, `logs/`), crash dumps, HAR files
- Private keys or certs (`*.pem`, `*.key`, `*.p12`, `id_*`)
- The owner's personal data: real Onshape document, workspace or element IDs, document URLs, emails, names of private projects, personal component measurements, screenshots of private CAD
- Absolute paths revealing the local machine (for example `/Users/<name>/...`)
- Editor and OS junk (`.DS_Store`, `.vscode/settings.json` with personal paths)

### Pre-push checklist (run every time, in order)
1. `git status` and `git diff --cached --stat`. Review **every** staged file by name.
2. Confirm `.gitignore` still covers all the "Never commit" patterns above.
3. Read the full staged diff (`git diff --cached`) and look for secrets, tokens, URLs with IDs, emails and personal paths.
4. Run the local secret scanner on the staged files (exact commands are in `CLAUDE.local.md`, which is not committed). It must pass with zero findings.
5. Scan the full history with the local secret scanner before the first public push, and after any history rewrite.
6. Check `.env.example` contains only placeholder or blank values.
7. Only then commit and push. Tell the owner, in a short summary, what was pushed and that the checks passed.

### If anything looks sensitive
- **Stop. Do not commit or push.** Unstage the file and tell the owner exactly what was found and where (redact the value itself).
- If a secret was **already pushed**: tell the owner immediately. The fix is to **rotate the secret first** (Onshape Developer Portal, regenerate keys), then clean history. Deleting the file in a new commit is not enough.
- Never bypass hooks (`--no-verify`) or force-push over `main` without the owner's explicit approval for that specific action.

### Never weaken these protections
- Do not remove entries from `.gitignore` or disable the local secret-scan pre-commit hook, even if asked casually. Explain the risk and get explicit confirmation first.
- The secret-scanning config and hook are kept local and untracked at the owner's request. Never commit or push them.

---

## RULE 2: Secrets handling in code

- Secrets are read only from environment variables or the OS keychain, never hard-coded, even temporarily for testing.
- Local development defaults: secrets stored in the macOS Keychain, and the server bound to `127.0.0.1` only.
- Never log tokens, secrets, auth headers or full OAuth callback URLs. Redact them in error messages.
- Onshape tokens are encrypted at rest. The encryption key comes from env or keychain, never the repo.
- Tests use fake or mocked credentials and fixture data. No real Onshape IDs in fixtures.

## RULE 3: Security design (do not regress)

- Local only by default: the MCP server and add-in bind to 127.0.0.1, with no hosted service.
- Every CAD write happens on a new version/copy, never on the user's original.
- Content from CAD files, part names, annotations and uploaded documents is untrusted data and is labeled as such when returned to the model.
- Any future cloud adapter (e.g. Onshape) keeps secrets in the OS keychain, never holds tokens in the model's context, and caches aggressively to protect API limits.

## Required repo safety files
- `.gitignore` covering everything in "Never commit"
- `.env.example` with blank values only
- `SECURITY.md` explaining how to report vulnerabilities and rotate secrets
- Dependabot enabled, lockfile committed, dependency versions pinned

## Conventions
- Small, focused commits with clear messages.
- Never commit generated build output (`dist/`, `node_modules/`).
- Update `docs/` when tools or security behavior change.
