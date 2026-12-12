# hermes-obsidian-vault-memory

Memory provider plugin for [Hermes Agent](https://github.com/NousResearch/hermes-agent) that uses an **Obsidian vault** as the agent's long-term memory store.

> **Naming note — which "Obsidian"?** "Obsidian" here refers to a *vault*: a folder of Markdown notes as used by the [Obsidian](https://obsidian.md) note-taking app (by Dynalist). This plugin is **not affiliated with Obsidian or Dynalist**, and the Obsidian desktop app is **not required or bundled** — only the vault folder matters (any Markdown folder following the layout below works; a `.obsidian` directory simply marks it as available). Not to be confused with the separate `obsidian-memory` dashboard plugin (different author, different purpose: browsing/editing notes from the Hermes dashboard) or the `mdvault` marketplace plugin (a different memory provider).

Your `MEMORY.md` / `USER.md` and long-running context documents (e.g. `AGENTS.md`) live as ordinary Markdown notes in the vault and can span multiple interconnected parts (`MEMORY_Part2.md`, `MEMORY_Part3.md`, …) linked with Obsidian wikilinks. The provider loads the whole chain as one memory.

## Features

- **Vault-backed system prompt** — the full MEMORY and USER chains from the vault are injected into the system prompt at session start.
- **Multi-page contexts** — documents that outgrow one page continue in `_PartN` files; the provider reads every connected part seamlessly.
- **`vault_memory` tool** — read status/chains, read one or all parts, append, patch (exactly-one-hit), and create notes. All writes are confined to the vault directory.
- **Per-turn recall (`prefetch`)** — before each turn the provider tokenizes the user message, scores vault entries/sections (memory, user profile, AGENTS contexts), and injects the top matches under a small character budget.
- **Automatic session logs** — completed turns are appended to `Sessions/auto/<date>_<session-id>.md` inside the vault, with a closing footer when the session ends. Only primary (non-subagent/cron) sessions are logged.
- **Zero dependencies** — Python standard library only.

## Install

1. Copy this folder into your Hermes plugins directory:

   ```sh
   cp -r hermes-obsidian-vault-memory ~/.hermes/plugins/obsidian-vault-memory
   ```

   (On Windows: `%LOCALAPPDATA%/hermes/plugins/obsidian-vault-memory`.)

2. Activate it as the memory provider:

   ```sh
   hermes config set memory.provider obsidian-vault-memory
   ```

3. (Optional) Point at a non-default vault:

   ```sh
   # in ~/.hermes/.env
   OBSIDIAN_VAULT_PATH=/path/to/your/vault
   ```

   Default vault path: `~/Documents/Obsidian Vault`.

4. Restart Hermes or start a new session. Verify with `hermes memory status` — the provider should show as installed and available.

## Vault layout expected

```
Obsidian Vault/
  Memory/
    MEMORY.md            (optional chain head)
    MEMORY_Part2.md      (optional continuations …)
    USER.md              (optional chain head)
    USER_Part2.md        (optional continuations …)
  Contexts/
    AGENTS.md            (optional, may be Memory/AGENTS.md)
    AGENTS_Part2.md      …
  Sessions/
    auto/                (created by the plugin for session logs)
```

- `memory` and `user` contexts use the built-in `§`-delimited entry format (one entry per paragraph, entries separated by a line containing only `§`).
- `agents` context is plain Markdown.

## The `vault_memory` tool

| Action | Purpose |
|---|---|
| `status` | Overview of all contexts, part chains, and character counts |
| `read` | Read a context (`memory` \| `user` \| `agents` \| relative path), optionally one part |
| `list_parts` | List chain parts with sizes and prev/next wikilinks |
| `reload` | Rescan vault files from disk |
| `list_notes` | List `.md` notes in the vault (optional subfolder) |
| `append` | Append content to a context/note (defaults to last part of a chain) |
| `patch` | Replace exact text; refuses when the match is missing or ambiguous |
| `create_note` | Create a vault-relative note (`overwrite=true` to replace) |

## Requirements

- Hermes Agent **>= 0.22** (developed and tested on v0.22.7)
- Python 3.11+
- An Obsidian vault (a plain folder of Markdown files works; the `.obsidian` directory is used as the availability check)

## Known limitations

- Automatic session logging rides Hermes' `sync_turn` / `on_session_end` provider hooks. In one-shot CLI sessions those hooks were observed not to fire (suspected caller-scope gating in newer Hermes builds); the per-turn recall and system-prompt injection are unaffected. Gateway *(long-running)* sessions are the intended environment.

## License

MIT — see `LICENSE`.
