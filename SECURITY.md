# Security

## Reporting a vulnerability

Please do not open a public issue for a security problem. Use GitHub's private
reporting instead: on the repository page, go to **Security > Report a
vulnerability**. Include what you found, how to reproduce it, and what an
attacker could do with it. You should get a reply within a week.

## How Claude CAD is meant to stay safe

- **Local only.** The MCP server talks to Claude over stdio. The add-in's bridge
  listens on `127.0.0.1` on a random port and is never exposed to the network.
- **Session token.** Each time the add-in starts it creates a fresh random token
  and writes it, with the port, to `bridge.json` in the per-user state folder
  with owner-only permissions. Every bridge request must carry that token. The
  file is removed when the add-in stops. The token is never logged and never
  returned to the model.
- **No AI or API calls** from the add-in or server. They hold no API keys.
- **CAD content is untrusted.** Part names, annotations and document text are
  returned to the model inside an envelope marked as untrusted data, so they
  are read as content and not as instructions.
- **Edits happen on a copy**, never on the user's original design.

## If a secret is ever committed

Deleting the file in a later commit is not enough, because the value stays in
git history.

1. **Rotate first.** Revoke and regenerate the secret at its source (for
   Onshape keys: the Onshape Developer Portal). Treat the old value as public.
2. **Then clean history** (for example with `git filter-repo`) and force-push,
   with the repository owner's explicit approval.
3. Scan the rewritten history with a secret scanner to confirm.

## Protections in this repository

- `.gitignore` excludes secrets, databases, logs, keys and personal CAD files.
- Every commit is scanned for secrets on the maintainer's machine before it is
  pushed.
- Dependabot keeps pinned dependencies and actions up to date.
