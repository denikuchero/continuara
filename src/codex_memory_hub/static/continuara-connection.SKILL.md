---
name: continuara-connection
description: Connect, inspect, update, repair, or disconnect a repository's Continuara integration, especially when MCP tools are missing, startup was degraded, credentials expired, or the user asks whether project state is connected.
---

# Continuara connection

Continuara uses a small local launcher and project-bound credential to expose its server operations through MCP. Skills guide lifecycle and recovery; they do not replace the authenticated MCP transport.

Resolve the repository root first. Inspect connection health without printing credential contents:

```bash
sh "${XDG_DATA_HOME:-$HOME/.local/share}/continuara/continuara-launcher.sh" --status
```

Report exactly one of these outcomes: connected; temporarily unavailable; reconnect required; or not installed. Never report connected merely because `.continuara/config.json` exists.

For an installed healthy binding, update only the verified local launcher/client/skills with `--update-only`, then tell the user to start a fresh harness session. This command never upgrades the server or database.

If status says reconnect required, do not delete or expose the credential. Tell the user to open the intended project in Continuara, generate one fresh connection command, and run it from this repository. The installer replaces the repository binding and verifies MCP before reporting success. Never guess a project slug or reuse a pairing command.

If the service is temporarily unavailable, keep the repository usable. State that remote Continuara reads and writes are unavailable and continue locally when the requested work permits it. Do not claim remote tasks, documentation, memory, checkpoints, or closeout were saved. Retry only when the user asks or at a meaningful closeout boundary.

Disconnect only on explicit request. Remove the harness MCP entry and repository binding deliberately; do not erase server data or unrelated local project files.
