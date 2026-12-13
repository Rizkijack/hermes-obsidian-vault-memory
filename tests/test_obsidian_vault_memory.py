"""Unit tests for the obsidian-vault-memory provider (v1.3.3).

Isolated: every test builds a throwaway vault in a temp directory and
points OBSIDIAN_VAULT_PATH at it. No real vault is touched.

Run from the repo root:
    python -m unittest discover -s tests -v
"""

import glob
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

DELIM = chr(10) + chr(167) + chr(10)  # "\n§\n" entry delimiter

# Locate the hermes-agent checkout so `agent.memory_provider` imports.
for _cand in (
    os.environ.get("HERMES_AGENT_PATH", ""),
    r"C:/Users/USER/AppData/Local/hermes/hermes-agent",
    str(Path.home() / ".hermes" / "hermes-agent"),
):
    if _cand and Path(_cand).is_dir() and _cand not in sys.path:
        sys.path.insert(0, _cand)

_PLUGIN = Path(__file__).resolve().parents[1] / "__init__.py"
_spec = importlib.util.spec_from_file_location("obsidian_vault_memory_plugin", _PLUGIN)
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)

E_RAM = "Device RAM budget: browser max one instance, check free RAM before launching"
E_WALLET = "Wallet address for testing is 0x3b19C7158372Efa5A576618d6a26aA3E6c8dD9B2 in full"
E_USER = "User prefers concise Indonesian responses for daily work"
E_USER2 = "Second user fact about the project layout on the G drive"


class VaultProviderCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._old_env = os.environ.get("OBSIDIAN_VAULT_PATH")
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        if self._old_env is None:
            os.environ.pop("OBSIDIAN_VAULT_PATH", None)
        else:
            os.environ["OBSIDIAN_VAULT_PATH"] = self._old_env

    def make_vault(self, label, memory_entries, user_entries, agents_text=""):
        vault = Path(self._tmp.name) / label
        (vault / ".obsidian").mkdir(parents=True)
        (vault / "Memory").mkdir(parents=True)
        (vault / "Contexts").mkdir(parents=True)
        (vault / "Memory" / "MEMORY.md").write_text(
            DELIM.join(memory_entries), encoding="utf-8")
        (vault / "Memory" / "USER.md").write_text(
            DELIM.join(user_entries), encoding="utf-8")
        if agents_text:
            (vault / "Contexts" / "AGENTS.md").write_text(agents_text, encoding="utf-8")
        return vault

    def make_provider(self, vault, session_id="test-session-1"):
        os.environ["OBSIDIAN_VAULT_PATH"] = str(vault)
        p = mod.ObsidianVaultMemoryProvider()
        p.initialize(session_id, agent_context="primary")
        return p

    def main_provider(self):
        filler = ["filler entry number %d %s" % (i, "x" * 200) for i in range(60)]
        vault = self.make_vault(
            "mainvault",
            [E_RAM, E_WALLET, E_RAM] + filler,
            [E_USER, E_USER2],
            agents_text=(
                "# Rules\n\nLong agents section text about vault layout and memory "
                "chains exceeding sixty characters for indexing purposes.\n\n"
                "## Second\n\nAnother long section about deployment steps and "
                "validation commands for the plugin repository sync process.\n"
            ),
        )
        return self.make_provider(vault), vault

    # -- snapshot -----------------------------------------------------------

    def test_entry_delimiter_vendored(self):
        self.assertEqual(mod.ENTRY_DELIMITER, DELIM)

    def test_snapshot_capped_and_deduped(self):
        p, _vault = self.main_provider()
        block = p.system_prompt_block()
        self.assertIn("MEMORY (Obsidian Vault)", block)
        self.assertEqual(block.count(E_RAM), 1, "duplicate entry must be deduped")
        self.assertIn("snapshot capped at 8000 chars", block)
        self.assertLess(len(block), 8500)

    def test_snapshot_small_vault_has_both_sections(self):
        vault = self.make_vault("smallvault", [E_RAM, E_WALLET], [E_USER, E_USER2])
        p = self.make_provider(vault)
        block = p.system_prompt_block()
        self.assertIn("MEMORY (Obsidian Vault)", block)
        self.assertIn("USER PROFILE (Obsidian Vault)", block)
        self.assertIn(E_USER, block)
        self.assertNotIn("snapshot capped", block)

    # -- prefetch -----------------------------------------------------------

    def test_prefetch_recall_restored(self):
        p, _vault = self.main_provider()
        out = p.prefetch("device RAM budget browser")
        self.assertIn("Device RAM budget", out)
        p.queue_prefetch("wallet address testing")
        self.assertIsNotNone(p.recall_status())

    def test_prefetch_budget_reduced_top2_x400(self):
        # v1.3.2: at most 2 chunks x 400 chars per turn (was top-3 x 650).
        entries = []
        for i in range(5):
            entries.append("alphaunique marker%02d %s" % (i, "z" * 600))
        vault = self.make_vault("prefetchbudget", entries, [E_USER])
        p = self.make_provider(vault)
        out = p.prefetch("alphaunique marker")
        self.assertTrue(p._prefetch_top_k == 2, p._prefetch_top_k)
        self.assertTrue(p._prefetch_chunk_chars == 400, p._prefetch_chunk_chars)
        self.assertEqual(p._recall_count, 2)
        parts = out.split("\n---\n")
        self.assertEqual(len(parts), 2)
        first = parts[0].split("\n", 1)[1] if "\n" in parts[0] else parts[0]
        for piece in (first, parts[1]):
            self.assertLessEqual(len(piece), len("[memory] ") + 400)
        self.assertLessEqual(len(out), len("Obsidian Vault recall:\n") + 2 * (len("[memory] ") + 400) + len("\n---\n"))

    def test_snippet_window_finds_deep_match(self):
        # v1.3.3: snippet is the best-matching 400-char window, not the head.
        p, _vault = self.main_provider()
        text = "filler head starts here " + ("q" * 500) + " needleterm haystacksegment tail"
        snip = p._snippet(text, {"needleterm", "haystacksegment"})
        self.assertIn("needleterm", snip)
        self.assertIn("haystacksegment", snip)
        self.assertLessEqual(len(snip), 400)
        self.assertFalse(snip.startswith("filler head"))

    def test_prefetch_skips_uncompetitive_second_chunk(self):
        # v1.3.3: a second chunk far below the winner's score is not injected.
        strong = "zebraunique " * 10 + "strongwinner marker text here"
        weak = "zebraunique once only weakloser entry text"
        vault = self.make_vault("adaptivevault", [strong, weak], [E_USER])
        p = self.make_provider(vault)
        out = p.prefetch("zebraunique")
        self.assertEqual(p._recall_count, 1)
        self.assertIn("strongwinner", out)
        self.assertNotIn("weakloser", out)

    def test_prefetch_dedupes_near_identical_chunks(self):
        # v1.3.3: near-duplicate chunks spend the budget only once.
        dup = "dupquery start " + ("sameprefix " * 30)
        other = "dupquery differenttail " + ("othervalue " * 30)
        vault = self.make_vault("dedupvault", [dup, dup, other], [E_USER])
        p = self.make_provider(vault)
        out = p.prefetch("dupquery")
        self.assertEqual(p._recall_count, 2)
        self.assertEqual(out.count("dupquery start"), 1)
        self.assertIn("differenttail", out)

    # -- turn logging dedupe -------------------------------------------------

    def test_turn_log_dedupes_sync_turn_and_post_llm_call(self):
        p, vault = self.main_provider()
        p.sync_turn("halo unique user text alpha", "jawaban unik beta",
                    session_id="test-session-1")
        p._on_post_llm_call(session_id="test-session-1",
                            user_message="halo unique user text alpha",
                            assistant_response="jawaban unik beta")
        logs = glob.glob(str(vault / "Sessions" / "auto" / "*test-session-1*"))
        self.assertEqual(len(logs), 1)
        content = Path(logs[0]).read_text(encoding="utf-8")
        self.assertEqual(content.count("halo unique user text alpha"), 1)
        self.assertEqual(content.count("## Turn 1"), 1)

        # post_llm_call alone (list-style message parts) logs the next turn once
        p._on_post_llm_call(session_id="test-session-1",
                            user_message=[{"text": "second turn user gamma"}],
                            assistant_response="second answer delta")
        p.sync_turn("second turn user gamma", "second answer delta",
                    session_id="test-session-1")
        content = Path(logs[0]).read_text(encoding="utf-8")
        self.assertEqual(content.count("second turn user gamma"), 1)
        self.assertIn("## Turn 2", content)

    # -- writes: append / patch / create_note --------------------------------

    def _tool(self, p, args):
        return json.loads(p.handle_tool_call("vault_memory", args))

    def test_append_atomic_and_lock_released(self):
        p, vault = self.main_provider()
        res = self._tool(p, {"action": "append", "target": "memory",
                             "content": "appended entry omega unique"})
        self.assertTrue(res["success"], res)
        text = (vault / "Memory" / "MEMORY.md").read_text(encoding="utf-8")
        self.assertIn("appended entry omega unique", text)
        self.assertEqual(list(vault.rglob("*.tmp.*")), [])
        self.assertFalse((vault / ".obsidian-vault-memory.lock").exists())

    def test_drift_backup_on_external_change(self):
        p, vault = self.main_provider()
        mem = vault / "Memory" / "MEMORY.md"
        mem.write_text(mem.read_text(encoding="utf-8") + DELIM + "external drift entry zeta",
                       encoding="utf-8")
        res = self._tool(p, {"action": "append", "target": "memory",
                             "content": "tool entry after drift"})
        self.assertTrue(res["success"], res)
        self.assertEqual(len(res.get("drift_backups", [])), 1, res)
        self.assertTrue(Path(res["drift_backups"][0]).exists())
        text = mem.read_text(encoding="utf-8")
        self.assertIn("external drift entry zeta", text)
        self.assertIn("tool entry after drift", text)

    def test_patch_unique_ok_ambiguous_refused(self):
        p, vault = self.main_provider()
        self._tool(p, {"action": "append", "target": "memory",
                       "content": "patchprobe unique target text"})
        res = self._tool(p, {"action": "patch", "target": "memory",
                             "old_text": "patchprobe unique target text",
                             "new_text": "patchprobe replaced text"})
        self.assertTrue(res["success"], res)

        self._tool(p, {"action": "append", "target": "memory",
                       "content": "ambiguousprobe ambiguousprobe"})
        res = self._tool(p, {"action": "patch", "target": "memory",
                             "old_text": "ambiguousprobe", "new_text": "zzz"})
        self.assertFalse(res["success"], res)

    def test_create_note_conflict_and_overwrite(self):
        p, vault = self.main_provider()
        res = self._tool(p, {"action": "create_note", "path": "Knowledge/note1.md",
                             "content": "# hi"})
        self.assertTrue(res["success"], res)
        res = self._tool(p, {"action": "create_note", "path": "Knowledge/note1.md",
                             "content": "# again"})
        self.assertFalse(res["success"], res)
        res = self._tool(p, {"action": "create_note", "path": "Knowledge/note1.md",
                             "content": "# again", "overwrite": True})
        self.assertTrue(res["success"], res)

    def test_read_delimited_dedupes_entries(self):
        p, _vault = self.main_provider()
        res = self._tool(p, {"action": "read", "target": "memory"})
        self.assertTrue(res["success"], res)
        self.assertEqual(res["entries"].count(E_RAM), 1)

    # -- lock -----------------------------------------------------------------

    def test_vault_lock_acquire_and_timeout(self):
        p, vault = self.main_provider()
        lock = vault / ".obsidian-vault-memory.lock"
        with p._vault_lock(timeout=1.0) as locked:
            self.assertTrue(locked)
            self.assertTrue(lock.exists())
        self.assertFalse(lock.exists())

        lock.write_text("99999 0", encoding="utf-8")  # fresh mtime: not stale
        with p._vault_lock(timeout=0.3) as locked:
            self.assertFalse(locked)
        lock.unlink(missing_ok=True)

    # -- snapshot section budgets (v1.3.1) ------------------------------------

    def test_snapshot_user_floor_not_starved_by_large_memory(self):
        # Regression guard (v1.3.0 flaw): a MEMORY chain larger than the
        # whole budget must not push the USER section out of the snapshot.
        p, _vault = self.main_provider()
        block = p.system_prompt_block()
        self.assertIn("USER PROFILE (Obsidian Vault)", block)
        self.assertIn(E_USER, block)
        self.assertIn(E_USER2, block)
        self.assertIn("snapshot capped at 8000 chars", block)  # memory overflow noted

    def test_snapshot_section_caps_and_memory_rollover(self):
        mem = ["memory anchor entry alpha unique"] + [
            "memfiller%02d %s" % (i, "x" * 200) for i in range(60)]
        usr = ["userentry%02d %s" % (i, "y" * 300) for i in range(20)]

        # Memory fills its 5500 floor -> user capped at its 2500 floor.
        vault = self.make_vault("sectvault", mem, usr)
        p = self.make_provider(vault)
        block = p.system_prompt_block()
        self.assertIn("memory anchor entry alpha unique", block)
        self.assertIn("memfiller00", block)
        self.assertNotIn("memfiller59", block)
        self.assertIn("userentry00", block)
        self.assertNotIn("userentry19", block)
        self.assertIn("snapshot capped at 8000 chars", block)

        # Small memory -> unused budget rolls over, all user entries fit.
        vault2 = self.make_vault("rollvault", ["memory anchor only entry here"], usr)
        p2 = self.make_provider(vault2)
        block2 = p2.system_prompt_block()
        self.assertIn("userentry19", block2)
        self.assertNotIn("snapshot capped", block2)

    # -- multi-part chains (probe coverage, made permanent) -------------------

    def test_multipart_chain_reads_all_parts(self):
        vault = self.make_vault("multipartvault",
                                ["entry alpha part one content here"], [E_USER])
        (vault / "Memory" / "MEMORY_Part2.md").write_text(
            "entry gamma from part two here", encoding="utf-8")
        (vault / "Memory" / "MEMORY_Part3.md").write_text(
            "entry delta from part three here", encoding="utf-8")
        p = self.make_provider(vault)

        combined = p._read_target("memory")
        self.assertIn("entry alpha part one", combined)
        self.assertIn("entry gamma from part two", combined)
        self.assertIn("entry delta from part three", combined)

        res = self._tool(p, {"action": "read", "target": "memory"})
        self.assertTrue(res["success"], res)
        self.assertEqual(res["total_parts"], 3)
        for marker in ("entry alpha part one", "entry gamma from part two",
                       "entry delta from part three"):
            self.assertTrue(any(marker in e for e in res["entries"]), res["entries"])

        lp = self._tool(p, {"action": "list_parts", "target": "memory"})
        self.assertTrue(lp["success"], lp)
        self.assertEqual(lp["total_parts"], 3)
        self.assertEqual([x["filename"] for x in lp["parts"]],
                         ["MEMORY.md", "MEMORY_Part2.md", "MEMORY_Part3.md"])

        st = self._tool(p, {"action": "status"})
        self.assertTrue(st["success"], st)
        self.assertEqual(st["contexts"]["memory"]["total_parts"], 3)

    def test_status_list_notes_reload_actions(self):
        p, vault = self.main_provider()
        st = self._tool(p, {"action": "status"})
        self.assertTrue(st["success"], st)
        self.assertIn("memory", st["contexts"])
        self.assertIn("user", st["contexts"])

        ln = self._tool(p, {"action": "list_notes"})
        self.assertTrue(ln["success"], ln)
        self.assertTrue(any(n.endswith("MEMORY.md") for n in ln["notes"]), ln)
        self.assertTrue(any(n.endswith("USER.md") for n in ln["notes"]), ln)

        user_file = vault / "Memory" / "USER.md"
        user_file.write_text(
            user_file.read_text(encoding="utf-8") + DELIM + "external reload entry epsilon",
            encoding="utf-8")
        res = self._tool(p, {"action": "reload"})
        self.assertTrue(res["success"], res)
        self.assertIn("external reload entry epsilon", p.system_prompt_block())

    def test_snapshot_frozen_until_reload(self):
        vault = self.make_vault("frozenvault", [E_RAM], [E_USER])
        p = self.make_provider(vault)
        before = p.system_prompt_block()
        res = self._tool(p, {"action": "append", "target": "memory",
                             "content": "frozen probe entry delta unique"})
        self.assertTrue(res["success"], res)
        self.assertEqual(p.system_prompt_block(), before)
        self.assertNotIn("frozen probe entry delta unique", p.system_prompt_block())
        res = self._tool(p, {"action": "reload"})
        self.assertTrue(res["success"], res)
        self.assertIn("frozen probe entry delta unique", p.system_prompt_block())

    def test_path_traversal_refused_on_writes(self):
        p, vault = self.main_provider()
        bad = self._tool(p, {"action": "create_note", "path": "../evil.md",
                             "content": "x"})
        self.assertFalse(bad["success"], bad)
        bad = self._tool(p, {"action": "create_note",
                             "path": "Knowledge/../../evil2.md", "content": "x"})
        self.assertFalse(bad["success"], bad)
        bad = self._tool(p, {"action": "append", "target": "../evil",
                             "content": "x"})
        self.assertFalse(bad["success"], bad)
        self.assertFalse((vault.parent / "evil.md").exists())
        self.assertFalse((vault.parent / "evil2.md").exists())
        self.assertFalse((vault / "evil.md").exists())

    # -- registration -----------------------------------------------------------

    def test_register_registers_provider_and_post_llm_call_hook(self):
        class FakeCtx:
            def __init__(self):
                self.providers = []
                self.hooks = []

            def register_memory_provider(self, provider):
                self.providers.append(provider)

            def register_hook(self, name, fn):
                self.hooks.append((name, fn))

        ctx = FakeCtx()
        mod.register(ctx)
        self.assertEqual(len(ctx.providers), 1)
        self.assertEqual(len(ctx.hooks), 1)
        name, fn = ctx.hooks[0]
        self.assertEqual(name, "post_llm_call")
        self.assertIs(fn.__self__, ctx.providers[0])


if __name__ == "__main__":
    unittest.main()
