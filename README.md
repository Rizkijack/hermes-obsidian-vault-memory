# hermes-obsidian-vault-memory

Memory provider plugin for [Hermes Agent](https://github.com/NousResearch/hermes-agent) that uses an **Obsidian vault** as the agent's long-term memory store.

> **Naming note — which "Obsidian"?** "Obsidian" here refers to a *vault*: a folder of Markdown notes as used by the [Obsidian](https://obsidian.md) note-taking app (by Dynalist). This plugin is **not affiliated with Obsidian or Dynalist**, and the Obsidian desktop app is **not required or bundled** — only the vault folder matters (any Markdown folder following the layout below works; a `.obsidian` directory simply marks it as available). Not to be confused with the separate `obsidian-memory` dashboard plugin (different author, different purpose: browsing/editing notes from the Hermes dashboard) or the `mdvault` marketplace plugin (a different memory provider).

Your `MEMORY.md` / `USER.md` and long-running context documents (e.g. `AGENTS.md`) live as ordinary Markdown notes in the vault and can span multiple interconnected parts (`MEMORY_Part2.md`, `MEMORY_Part3.md`, …) linked with Obsidian wikilinks. The provider reads the whole chain as one memory (the system-prompt snapshot itself is budget-capped; see Features).

## Features

- **Vault-backed system prompt** — MEMORY and USER entries from the vault are injected into the system prompt at session start as a frozen, budget-capped snapshot (not the unbounded full chains; see the next bullet).
- **Frozen, budget-capped snapshot** — the system-prompt block is built once per session (8000-char total budget split per section — memory floor 5500 chars, user floor 2500 chars, unused memory budget rolls over to the user section — duplicate entries deduped, overflow noted); refresh happens on reload or session switch. Full chains remain available via the `vault_memory` tool and per-turn recall.
- **Multi-page contexts** — documents that outgrow one page continue in `_PartN` files; the provider reads every connected part seamlessly.
- **`vault_memory` tool** — read status/chains, read one or all parts, append, patch (exactly-one-hit), and create notes. All writes are confined to the vault directory.
- **Per-turn recall (`prefetch`)** — before each turn the provider tokenizes the user message, scores vault entries/sections (memory, user profile, AGENTS contexts), and injects the best-matching ≤400-char window of the top match (a second window only when its score reaches 30% of the winner's; near-duplicate chunks are skipped) — at most ~800 chars per turn, spent only on dense relevant slices.
- **Automatic session logs** — completed turns are appended to `Sessions/auto/<date>_<session-id>.md` inside the vault, with a closing footer when the session ends. Only primary (non-subagent/cron) sessions are logged. Capture rides the `post_llm_call` plugin hook and is deduplicated against the `sync_turn` provider path by content hash, so whichever path fires first wins and the other is a no-op.
- **Write integrity** — `append`/`patch`/`create_note` run under a vault lock (`.obsidian-vault-memory.lock`, stale locks reclaimable after 30s), write atomically (temp file + rename), and snapshot the current on-disk content to `Memory/.drift-backups/` when a file changed externally since the provider last scanned it. Lock timeouts fail the write instead of racing.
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

- Automatic session logging primarily rides the `post_llm_call` plugin hook (fired at turn finalize), deduplicated against the `sync_turn`/`on_session_end` provider hooks. In one-shot CLI sessions provider hooks were observed not to fire (suspected caller-scope gating in newer Hermes builds); the per-turn recall and system-prompt injection are unaffected. Gateway *(long-running)* sessions are the intended environment.
- The system-prompt snapshot is capped at 8000 chars total (per-section floors: memory 5500 / user 2500, with unused memory budget rolling over to user). Entries beyond the cap are omitted from the prompt — with the omission noted in the snapshot itself — but remain available in full via `vault_memory` read and per-turn prefetch recall.
- Turn-log deduplication keys on the first 200 chars of user+assistant content plus the session id, so two genuinely identical consecutive turns collapse into a single log entry (by design, to keep the `post_llm_call` and `sync_turn` capture paths from double-logging the same turn).

## Tests

```sh
python -m unittest discover -s tests -v
```

The suite builds throwaway vaults in a temp directory (snapshot cap/dedupe and per-section budget floors with rollover, user-floor starvation guard, prefetch recall budget (top-2 x 400 best-matching windows, adaptive second chunk, near-duplicate skip), multi-part chain reads, status/list_parts/list_notes/reload actions, snapshot frozen-until-reload, path-traversal refusal on writes, turn-log deduplication, atomic writes, drift backups, patch ambiguity refusal, lock timeout, hook registration) and never touches a real vault.

## License

MIT — see `LICENSE`.
