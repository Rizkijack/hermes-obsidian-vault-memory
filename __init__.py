"""obsidian-vault-memory — MEMORY.md/USER.md & Contexts served from an Obsidian vault.

Supports multi-page contexts: when a context note reaches capacity, it can span
across interconnected notes (_Part2.md, _Part3.md, etc.) with reciprocal Obsidian
wikilinks. The provider reads all connected parts seamlessly into memory and tools.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent.memory_provider import MemoryProvider, RecallStatus

logger = logging.getLogger(__name__)

DEFAULT_VAULT = str(Path.home() / "Documents" / "Obsidian Vault")

ENTRY_DELIMITER = "\n§\n"  # same format as the Hermes built-in store; vendored to avoid private imports

_VAULT_MEMORY_SCHEMA = {
    "name": "vault_memory",
    "description": (
        "Read, inspect, reload, and write Obsidian Vault memory & multi-page context notes. "
        "Supports multi-page documents (e.g. AGENTS.md, MEMORY.md) where long contexts "
        "span across interconnected notes with bidirectional wikilinks.\n\n"
        "ACTIONS:\n"
        "• status — overview of all contexts, multi-page chains, and character counts.\n"
        "• read — read context (target=memory|user|agents|<path>, optional part=N).\n"
        "• list_parts — list all connected parts of a context with sizes and links.\n"
        "• reload — rescan vault files from disk.\n"
        "• list_notes — list .md notes in vault (optional subfolder).\n"
        "• append — append content to a context/note (defaults to last part of a chain).\n"
        "• patch — replace exact text; refuse when old_text is missing or ambiguous.\n"
        "• create_note — create/overwrite a vault-relative note.\n\n"
        "All writes are confined to the vault directory."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["status", "read", "list_parts", "reload", "list_notes", "append", "patch", "create_note"],
            },
            "target": {
                "type": "string",
                "description": "Which context (memory | user | agents | relative file path).",
            },
            "part": {
                "type": "integer",
                "description": "Optional specific part number to read (default all parts aggregated).",
            },
            "subfolder": {
                "type": "string",
                "description": "Vault subfolder for list_notes (default: root).",
            },
            "content": {"type": "string", "description": "Text to append or write."},
            "old_text": {"type": "string", "description": "Exact text to replace for action=patch."},
            "new_text": {"type": "string", "description": "Replacement text for action=patch."},
            "path": {"type": "string", "description": "Vault-relative note path for action=create_note."},
            "overwrite": {"type": "boolean", "description": "Allow create_note to overwrite an existing note."},
        },
        "required": ["action"],
    },
}


def _resolve_vault_path() -> Path:
    raw = os.environ.get("OBSIDIAN_VAULT_PATH", "").strip()
    if raw:
        return Path(raw)
    return Path(DEFAULT_VAULT)


def _resolve_target_chain(vault_dir: Path, target: str) -> tuple[str, list[Path], str]:
    t = (target or "memory").strip().replace("\\", "/")
    if t.lower() == "memory":
        canonical = "memory"
        base = vault_dir / "Memory" / "MEMORY.md"
        fmt = "delimited"
    elif t.lower() == "user":
        canonical = "user"
        base = vault_dir / "Memory" / "USER.md"
        fmt = "delimited"
    elif t.lower() == "agents":
        canonical = "agents"
        base = vault_dir / "Contexts" / "AGENTS.md"
        if not base.exists() and (vault_dir / "Memory" / "AGENTS.md").exists():
            base = vault_dir / "Memory" / "AGENTS.md"
        fmt = "markdown"
    else:
        p = Path(t)
        if not p.suffix:
            p = p.with_suffix(".md")
        base = vault_dir / p
        canonical = base.stem.lower()
        fmt = "markdown"

    parts: list[Path] = []
    if base.exists():
        parts.append(base)

    parent = base.parent
    stem = base.stem
    if parent.exists():
        pattern = re.compile(rf"^{re.escape(stem)}_(?:Part|Page)(\d+)\.md$", re.IGNORECASE)
        numbered: list[tuple[int, Path]] = []
        for f in parent.iterdir():
            if not f.is_file():
                continue
            m = pattern.match(f.name)
            if m:
                numbered.append((int(m.group(1)), f))
        numbered.sort(key=lambda x: x[0])
        for _, p_path in numbered:
            parts.append(p_path)

    return canonical, parts, fmt



def _safe_note_path(vault: Path, rel: str) -> Path:
    raw = (rel or "").strip().replace("\\", "/")
    if not raw:
        raise ValueError("path is required")
    p = Path(raw)
    if p.is_absolute() or ".." in p.parts:
        raise ValueError("path must stay inside the vault")
    target = (vault / p).resolve()
    if not target.is_relative_to(vault.resolve()):
        raise ValueError("path must stay inside the vault")
    return target


def _resolve_target_base(vault: Path, target: str) -> Path:
    t = (target or "memory").strip().replace("\\", "/")
    if t.lower() == "memory":
        return vault / "Memory" / "MEMORY.md"
    if t.lower() == "user":
        return vault / "Memory" / "USER.md"
    if t.lower() == "agents":
        p = vault / "Contexts" / "AGENTS.md"
        if not p.exists() and (vault / "Memory" / "AGENTS.md").exists():
            return vault / "Memory" / "AGENTS.md"
        return p
    p = Path(t)
    if not p.suffix:
        p = p.with_suffix(".md")
    return _safe_note_path(vault, str(p))


def _resolve_write_part(vault: Path, target: str, part=None) -> Path:
    _, parts, _ = _resolve_target_chain(vault, target)
    if part is not None:
        if not isinstance(part, int) or part < 1 or part > len(parts):
            raise ValueError(f"part out of range (1..{len(parts)})")
        return parts[part - 1]
    return parts[-1] if parts else _resolve_target_base(vault, target)


class ObsidianVaultMemoryProvider(MemoryProvider):
    """Vault-backed memory provider supporting multi-page connected contexts."""

    def __init__(self) -> None:
        self._vault = _resolve_vault_path()
        self._last_signature: Dict[str, str] = {}
        self._file_sigs: Dict[str, str] = {}
        self._prompt_snapshot = ""
        self._snapshot_budget_chars = 8000
        # Per-section floors summing to the total budget: a large MEMORY
        # chain must not starve the USER section (known v1.3.0 flaw).
        # Unused memory budget rolls over to the user section.
        self._snapshot_section_floors = {"memory": 5500, "user": 2500}
        # Per-turn prefetch budget (v1.3.2, lowered from top-3 x 650 chars):
        # at most 2 chunks x 400 chars are injected per turn (~800 chars
        # total) so recall does not inflate every request's context.
        self._prefetch_top_k = 2
        self._prefetch_chunk_chars = 400
        self._logged_turn_keys: set = set()
        self._session_id = ""
        self._agent_context = ""
        self._index_cache: List[Dict[str, str]] = []
        self._index_sig = ""
        self._recall_count = 0
        self._turn_count = 0
        self._log_lock = threading.Lock()

    @property
    def name(self) -> str:
        return "obsidian-vault"

    def unavailable_reason(self) -> str:
        return f"Obsidian vault not found at {self._vault} (set OBSIDIAN_VAULT_PATH)"

    def is_available(self) -> bool:
        return (self._vault / ".obsidian").is_dir()

    def identity_signature(self) -> Dict[str, Any]:
        return {"obsidian_vault": str(self._vault)}

    def initialize(self, session_id: str, **kwargs) -> None:
        self._vault = _resolve_vault_path()
        (self._vault / "Memory").mkdir(parents=True, exist_ok=True)
        (self._vault / "Contexts").mkdir(parents=True, exist_ok=True)
        (self._vault / "Sessions" / "auto").mkdir(parents=True, exist_ok=True)
        self._session_id = session_id or ""
        self._agent_context = str(kwargs.get("agent_context") or "")
        self._scan()
        self._prompt_snapshot = self._build_snapshot()
        logger.info("obsidian-vault memory active: %s", self._vault)

    def shutdown(self) -> None:
        return None

    def system_prompt_block(self) -> str:
        if not self.is_available():
            return ""
        if not self._prompt_snapshot:
            self._prompt_snapshot = self._build_snapshot()
        return self._prompt_snapshot

    # -- per-turn recall (prefetch) ------------------------------------------

    def _index_signature(self) -> str:
        bits = []
        for tgt in ("memory", "user", "agents"):
            _, parts, _ = _resolve_target_chain(self._vault, tgt)
            for p in parts:
                try:
                    bits.append(f"{p.name}:{p.stat().st_mtime}:{p.stat().st_size}")
                except OSError:
                    bits.append(f"{p.name}:missing")
        return "|".join(bits)

    def _ensure_index(self) -> List[Dict[str, str]]:
        sig = self._index_signature()
        if sig == self._index_sig and self._index_cache:
            return self._index_cache
        chunks: List[Dict[str, str]] = []
        for tgt in ("memory", "user"):
            for e in self._entries(tgt):
                t = e.strip()
                if len(t) >= 20:
                    chunks.append({"src": tgt, "title": t[:60], "text": t})
        agents = self._read_target("agents")
        if agents:
            for piece in re.split(r"\n(?=#{1,3}\s)", agents):
                t = piece.strip()
                if len(t) >= 60:
                    lines = t.splitlines()
                    chunks.append({"src": "agents", "title": lines[0][:60] if lines else "", "text": t})
        self._index_cache = chunks
        self._index_sig = sig
        return chunks

    @staticmethod
    def _tokenize(text: str) -> List[str]:
        low = (text or "").lower()
        toks = [t for t in re.findall(r"[a-z0-9][a-z0-9_-]*", low) if len(t) >= 3]
        toks += [ch for ch in low if "\u4e00" <= ch <= "\u9fff" or "\u3040" <= ch <= "\u30ff" or "\uac00" <= ch <= "\ud7a3"]
        return toks

    def _snippet(self, text: str, terms) -> str:
        """Best-matching window of at most _prefetch_chunk_chars chars.

        Head truncation wastes the budget when the matching terms sit deep
        in a long entry. Candidate windows are anchored on term occurrences;
        the winner maximizes distinct query terms in-window, then capped
        term frequency (earliest start breaks ties) — the densest relevant
        slice per injected char.
        """
        limit = self._prefetch_chunk_chars
        if len(text) <= limit:
            return text
        low = text.lower()
        starts = set()
        for t in terms:
            pos = low.find(t)
            seen = 0
            while pos != -1 and seen < 20:
                starts.add(min(max(pos - 60, 0), len(text) - limit))
                seen += 1
                pos = low.find(t, pos + 1)
        if not starts:
            return text[:limit]
        best_start, best_key = 0, (-1, -1)
        for s in starts:
            win = low[s:s + limit]
            key = (sum(1 for t in terms if t in win),
                   sum(min(win.count(t), 5) for t in terms))
            if key > best_key or (key == best_key and s < best_start):
                best_start, best_key = s, key
        return text[best_start:best_start + limit]

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        if not self.is_available():
            self._recall_count = 0
            return ""
        try:
            chunks = self._ensure_index()
        except Exception as exc:
            logger.warning("obsidian prefetch index failed: %s", exc)
            self._recall_count = 0
            return ""
        terms = set(self._tokenize(query))
        if not terms:
            self._recall_count = 0
            return ""
        scored = []
        for c in chunks:
            low = c["text"].lower()
            score = sum(min(low.count(t), 5) for t in terms)
            if score > 0:
                scored.append((score, c))
        scored.sort(key=lambda x: x[0], reverse=True)
        # Diversity + competitiveness: skip near-duplicate chunks, and only
        # spend context on a second chunk when its score reaches 30% of the
        # winner's — maximum relevance per injected char.
        top: List[Dict[str, str]] = []
        seen_keys = set()
        top_score = scored[0][0] if scored else 0
        for sc, c in scored:
            if len(top) >= self._prefetch_top_k:
                break
            if top and sc < max(1, 0.3 * top_score):
                break
            key = " ".join(c["text"][:120].lower().split())
            if key in seen_keys:
                continue
            seen_keys.add(key)
            top.append(c)
        self._recall_count = len(top)
        if not top:
            return ""
        pieces = [f"[{c['src']}] {self._snippet(c['text'], terms)}" for c in top]
        return "Obsidian Vault recall:\n" + "\n---\n".join(pieces)

    def queue_prefetch(self, query: str, *, session_id: str = "") -> None:
        try:
            self._ensure_index()
        except Exception:
            pass

    def recall_status(self) -> Optional[RecallStatus]:
        if self._recall_count <= 0:
            return None
        return RecallStatus(provider_label="obsidian-vault", count=self._recall_count)

    def _is_primary(self) -> bool:
        return (self._agent_context or "").strip().lower() in ("", "primary")

    def _log_path(self, session_id: str) -> Path:
        sid = re.sub(r"[^A-Za-z0-9_-]+", "-", (session_id or self._session_id or "unknown")).strip("-")[:32] or "unknown"
        day = datetime.now().strftime("%Y-%m-%d")
        return self._vault / "Sessions" / "auto" / f"{day}_{sid}.md"

    def _append_session_log(self, session_id: str, block: str) -> None:
        path = self._log_path(session_id)
        with self._log_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                path.write_text(
                    f"# Session log {session_id or self._session_id}\n\nstarted {datetime.now().isoformat(timespec='seconds')}\n",
                    encoding="utf-8",
                )
            with path.open("a", encoding="utf-8") as fh:
                fh.write(block)

    def _log_turn_once(self, user_content: str, assistant_content: str, session_id: str = "") -> bool:
        sid = session_id or self._session_id
        key_src = f"{(user_content or '')[:200]}\x00{(assistant_content or '')[:200]}"
        key = hashlib.sha256(key_src.encode("utf-8", "ignore")).hexdigest()[:16] + ":" + sid
        if key in self._logged_turn_keys:
            return False
        self._logged_turn_keys.add(key)
        self._turn_count += 1
        ts = datetime.now().strftime("%H:%M:%S")
        u = (user_content or "")[:600]
        a = (assistant_content or "")[:1000]
        self._append_session_log(
            sid,
            f"\n## Turn {self._turn_count} \u00b7 {ts}\n**User:** {u}\n\n**Assistant:** {a}\n",
        )
        return True

    def _on_post_llm_call(self, session_id: str = "", user_message: Any = None,
                          assistant_response: Any = None, **_) -> None:
        """Plugin hook (post_llm_call): capture completed turns independently
        of the MemoryManager sync path. Deduped against sync_turn by content
        hash, so whichever path fires first wins and the other is a no-op."""
        try:
            if not self._is_primary():
                return

            def _flat(v: Any) -> str:
                if isinstance(v, list):
                    return "\n".join(str(p.get("text", "")) for p in v if isinstance(p, dict))
                return str(v or "")

            self._log_turn_once(_flat(user_message), _flat(assistant_response), session_id or self._session_id)
        except Exception as exc:
            logger.warning("obsidian post_llm_call log failed: %s", exc)

    def sync_turn(
        self, user_content: str, assistant_content: str, *,
        session_id: str = "", messages: Optional[List[Dict[str, Any]]] = None,
        **kwargs,
    ) -> None:
        if not self._is_primary():
            return
        try:
            self._log_turn_once(user_content, assistant_content, session_id or self._session_id)
        except Exception as exc:
            logger.warning("obsidian session log failed: %s", exc)

    def on_session_end(self, messages: List[Dict[str, Any]]) -> None:
        if not self._is_primary():
            return
        try:
            path = self._log_path(self._session_id)
            if not path.exists() and messages:
                blocks: List[str] = []
                n = 0
                for m in messages:
                    if not isinstance(m, dict):
                        continue
                    role = m.get("role")
                    content = m.get("content")
                    if isinstance(content, list):
                        content = "\n".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
                    if role == "user" and content:
                        n += 1
                        blocks.append(f"\n## Turn {n}\n**User:** {str(content)[:600]}\n")
                    elif role == "assistant" and content:
                        blocks.append(f"\n**Assistant:** {str(content)[:1000]}\n")
                if blocks:
                    self._append_session_log(self._session_id, "".join(blocks))
                    self._turn_count = max(self._turn_count, n)
            ts = datetime.now().strftime("%H:%M:%S")
            self._append_session_log(
                self._session_id,
                f"\n---\nsession ended {ts} \u00b7 turns logged: {self._turn_count} \u00b7 messages: {len(messages or [])}\n",
            )
        except Exception as exc:
            logger.warning("obsidian session-end log failed: %s", exc)

    def on_session_switch(
        self, new_session_id: str, *, parent_session_id: str = "",
        reset: bool = False, rewound: bool = False, **kwargs,
    ) -> None:
        self._session_id = new_session_id or ""
        self._turn_count = 0
        self._logged_turn_keys.clear()
        try:
            self._prompt_snapshot = self._build_snapshot()
        except Exception:
            self._prompt_snapshot = ""

    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        return [_VAULT_MEMORY_SCHEMA]

    def handle_tool_call(self, tool_name: str, args: Dict[str, Any], **kwargs) -> str:
        if tool_name != "vault_memory":
            return '{"success": false, "error": "unknown tool"}'

        action = args.get("action")
        if action == "status":
            out: Dict[str, Any] = {"success": True, "vault": str(self._vault), "contexts": {}}
            for tgt in ["memory", "user", "agents"]:
                c, parts, fmt = _resolve_target_chain(self._vault, tgt)
                if parts:
                    total_sz = sum(p.stat().st_size for p in parts if p.exists())
                    out["contexts"][tgt] = {
                        "format": fmt,
                        "total_parts": len(parts),
                        "total_chars": total_sz,
                        "parts": [{"part": i, "filename": p.name, "chars": p.stat().st_size} for i, p in enumerate(parts, 1)],
                    }
            return json.dumps(out, ensure_ascii=False, indent=2)

        if action == "read":
            target = args.get("target", "memory")
            part_num = args.get("part")
            c, parts, fmt = _resolve_target_chain(self._vault, target)
            if not parts:
                return json.dumps({"success": False, "error": f"target not found: {target}"})

            if part_num is not None and part_num > 0:
                if part_num > len(parts):
                    return json.dumps({"success": False, "error": f"part {part_num} out of range ({len(parts)} parts)"})
                p = parts[part_num - 1]
                return json.dumps({
                    "success": True,
                    "target": target,
                    "part": part_num,
                    "total_parts": len(parts),
                    "filename": p.name,
                    "path": str(p),
                    "chars": p.stat().st_size,
                    "content": p.read_text(encoding="utf-8-sig", errors="replace"),
                }, ensure_ascii=False, indent=2)

            # Combined read
            if fmt == "delimited":
                entries = self._entries(target)
                return json.dumps({
                    "success": True,
                    "target": target,
                    "total_parts": len(parts),
                    "total_entries": len(entries),
                    "parts": [p.name for p in parts],
                    "entries": entries,
                }, ensure_ascii=False, indent=2)
            else:
                clean_sections = []
                for p in parts:
                    t = p.read_text(encoding="utf-8-sig", errors="replace")
                    t = re.sub(r"^---\n[\s\S]*?\n---\n*", "", t)
                    t = re.sub(r"^(?:>.*?(\n|$))+", "", t, flags=re.MULTILINE).strip()
                    t = re.sub(r"(?:---\s*\n+)?(?:>.*?(\n|$))+\s*$", "", t, flags=re.MULTILINE).strip()
                    if t:
                        clean_sections.append(t)
                return json.dumps({
                    "success": True,
                    "target": target,
                    "total_parts": len(parts),
                    "parts": [p.name for p in parts],
                    "content": "\n\n---\n\n".join(clean_sections),
                }, ensure_ascii=False, indent=2)

        if action == "list_parts":
            target = args.get("target", "memory")
            c, parts, fmt = _resolve_target_chain(self._vault, target)
            return json.dumps({
                "success": True,
                "target": target,
                "total_parts": len(parts),
                "parts": [
                    {
                        "part": i,
                        "filename": p.name,
                        "path": str(p),
                        "chars": p.stat().st_size,
                        "prev_part": parts[i - 2].name if i > 1 else None,
                        "next_part": parts[i].name if i < len(parts) else None,
                    }
                    for i, p in enumerate(parts, 1)
                ],
            }, ensure_ascii=False, indent=2)

        if action == "reload":
            self._scan()
            self._prompt_snapshot = self._build_snapshot()
            return '{"success": true, "note": "vault memory files rescanned"}'

        if action == "list_notes":
            sub = (args.get("subfolder") or "").strip()
            base = self._vault / sub if sub else self._vault
            if not base.is_dir():
                return '{"success": false, "error": "subfolder not found"}'
            notes = sorted(str(p.relative_to(self._vault)) for p in base.rglob("*.md"))
            return json.dumps({"success": True, "count": len(notes), "notes": notes},
                              ensure_ascii=False, indent=2)

        if action in {"append", "patch", "create_note"}:
            _lock_cm = self._vault_lock()
            _locked = _lock_cm.__enter__()
            _drift_backups: List[str] = []
            try:
                if not _locked:
                    return '{"success": false, "error": "vault lock timeout (another writer holds it)"}'
                if action == "append":
                    content = args.get("content")
                    if not isinstance(content, str) or not content.strip():
                        return '{"success": false, "error": "content is required"}'
                    target_path = _resolve_write_part(self._vault, args.get("target", "memory"), args.get("part"))
                    target_path.parent.mkdir(parents=True, exist_ok=True)
                    _bak = self._drift_check(target_path)
                    if _bak:
                        _drift_backups.append(_bak)
                    old = target_path.read_text(encoding="utf-8-sig", errors="replace") if target_path.exists() else ""
                    sep = "" if not old or old.endswith("\n") else "\n"
                    self._atomic_write(target_path, old + sep + content.rstrip("\n") + "\n")
                elif action == "patch":
                    old_text = args.get("old_text")
                    new_text = args.get("new_text")
                    if not isinstance(old_text, str) or not old_text:
                        return '{"success": false, "error": "old_text is required"}'
                    if not isinstance(new_text, str):
                        return '{"success": false, "error": "new_text is required"}'
                    _, parts, _ = _resolve_target_chain(self._vault, args.get("target", "memory"))
                    candidates = parts or [_resolve_target_base(self._vault, args.get("target", "memory"))]
                    hits = []
                    for fp in candidates:
                        if not fp.exists():
                            continue
                        txt = fp.read_text(encoding="utf-8-sig", errors="replace")
                        if old_text in txt:
                            hits.append((fp, txt))
                    if len(hits) != 1:
                        return json.dumps({"success": False, "error": f"old_text matched {len(hits)} parts; expected exactly 1"}, ensure_ascii=False)
                    target_path, txt = hits[0]
                    _bak = self._drift_check(target_path)
                    if _bak:
                        _drift_backups.append(_bak)
                        txt = target_path.read_text(encoding="utf-8-sig", errors="replace")
                    if txt.count(old_text) != 1:
                        return json.dumps({"success": False, "error": f"old_text occurs {txt.count(old_text)} times in target"}, ensure_ascii=False)
                    self._atomic_write(target_path, txt.replace(old_text, new_text))
                else:
                    target_path = _safe_note_path(self._vault, args.get("path"))
                    if target_path.exists() and not bool(args.get("overwrite", False)):
                        return json.dumps({"success": False, "error": "note exists; set overwrite=true"}, ensure_ascii=False)
                    target_path.parent.mkdir(parents=True, exist_ok=True)
                    content = args.get("content", "")
                    if not isinstance(content, str):
                        return '{"success": false, "error": "content must be a string"}'
                    _bak = self._drift_check(target_path)
                    if _bak:
                        _drift_backups.append(_bak)
                    self._atomic_write(target_path, content)
                self._scan()
                return json.dumps({"success": True, "action": action, "path": str(target_path),
                                   "bytes": target_path.stat().st_size,
                                   "drift_backups": _drift_backups}, ensure_ascii=False)
            except Exception as exc:
                return json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False)
            finally:
                _lock_cm.__exit__(None, None, None)

        return '{"success": false, "error": "unknown action"}'

    def _read_target(self, target: str) -> str:
        c, parts, fmt = _resolve_target_chain(self._vault, target)
        if not parts:
            return ""
        texts = []
        for p in parts:
            try:
                t = p.read_text(encoding="utf-8-sig", errors="replace").strip()
                if t:
                    texts.append(t)
            except OSError as exc:
                logger.warning("vault memory read failed (%s): %s", p, exc)
        if fmt == "delimited":
            entries = []
            for t in texts:
                entries.extend([e.strip("\n ") for e in t.split(ENTRY_DELIMITER) if e.strip("\n ")])
            entries = list(dict.fromkeys(entries))
            return ENTRY_DELIMITER.join(entries) + (ENTRY_DELIMITER if entries else "")
        return "\n\n".join(texts)

    def _entries(self, target: str) -> List[str]:
        text = self._read_target(target)
        if not text:
            return []
        return list(dict.fromkeys(e for e in text.split(ENTRY_DELIMITER) if e.strip()))

    # -- integrity layer: lock, drift backup, atomic write -------------------

    def _sig_of(self, path: Path) -> str:
        try:
            st = path.stat()
            h = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
            return f"{st.st_mtime_ns}:{st.st_size}:{h}"
        except OSError:
            return "missing"

    @contextmanager
    def _vault_lock(self, timeout: float = 10.0):
        lock_path = self._vault / ".obsidian-vault-memory.lock"
        deadline = time.time() + timeout
        fd = None
        while time.time() < deadline:
            try:
                fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, f"{os.getpid()} {time.time():.0f}".encode())
                break
            except FileExistsError:
                try:
                    if time.time() - lock_path.stat().st_mtime > 30:
                        lock_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                time.sleep(0.05)
        try:
            yield fd is not None
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _atomic_write(self, path: Path, text: str) -> None:
        tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)

    def _drift_check(self, path: Path) -> Optional[str]:
        """If the file changed on disk since we last scanned/read it, snapshot
        the current on-disk content under Memory/.drift-backups/ and return
        its path. Caller must hold the vault lock."""
        known = self._file_sigs.get(str(path))
        if known is None or not path.exists():
            return None
        if self._sig_of(path) == known:
            return None
        try:
            raw = path.read_text(encoding="utf-8-sig", errors="replace")
            bak_dir = self._vault / "Memory" / ".drift-backups"
            bak_dir.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d-%H%M%S")
            bak = bak_dir / f"{ts}_{path.name}"
            bak.write_text(raw, encoding="utf-8")
            return str(bak)
        except OSError as exc:
            logger.warning("drift backup failed (%s): %s", path, exc)
            return None

    def _build_snapshot(self) -> str:
        """Frozen, budget-capped, deduped system-prompt snapshot (built once
        per session in initialize(); refreshed only on reload/session switch).
        Budget is allocated per section (memory floor 5500 / user floor 2500
        of the 8000 total; unused memory budget rolls over to user) so a
        large MEMORY chain cannot starve the USER profile section."""
        if not self.is_available():
            return ""
        sections: List[str] = []
        omitted = 0
        rollover = 0
        for tgt, header in (("memory", "MEMORY (Obsidian Vault)"), ("user", "USER PROFILE (Obsidian Vault)")):
            budget = self._snapshot_section_floors.get(tgt, self._snapshot_budget_chars) + rollover
            entries = list(dict.fromkeys(self._entries(tgt)))
            if not entries:
                rollover = budget
                continue
            kept: List[str] = []
            for e in entries:
                cost = len(e) + len(ENTRY_DELIMITER)
                if cost <= budget:
                    kept.append(e)
                    budget -= cost
                else:
                    omitted += cost
            rollover = budget
            if kept:
                sections.append(header + "\n" + ENTRY_DELIMITER.join(kept))
        if omitted:
            sections.append(
                f"[... snapshot capped at {self._snapshot_budget_chars} chars for token economy; "
                f"~{omitted} chars omitted \u2014 full chains via vault_memory read, per-turn recall via prefetch]"
            )
        return ("\n" + "-" * 40 + "\n").join(sections)

    def _scan(self) -> None:
        for tgt in ["memory", "user", "agents"]:
            c, parts, _ = _resolve_target_chain(self._vault, tgt)
            for p in parts:
                try:
                    sig = str(p.stat().st_mtime) if p.exists() else ""
                except OSError:
                    sig = ""
                self._last_signature[f"{tgt}:{p.name}"] = sig
                self._file_sigs[str(p)] = self._sig_of(p) if p.exists() else "missing"


def register(ctx) -> None:
    provider = ObsidianVaultMemoryProvider()
    ctx.register_memory_provider(provider)
    try:
        ctx.register_hook("post_llm_call", provider._on_post_llm_call)
    except Exception:
        pass
