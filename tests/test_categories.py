#!/usr/bin/env python3
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from hermes_brain_sync import SYNC_CATEGORIES, resolve_categories, sync_brain


class TestCategorySelection(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="test_brain_cats_")
        self.agent_root = Path(self.test_dir) / "agent"
        self.vault_dir = Path(self.test_dir) / "vault"
        for cat in ("memories", "skills", "scripts"):
            (self.agent_root / cat).mkdir(parents=True)
        (self.agent_root / "memories" / "profile.md").write_text("user notes", encoding="utf-8")
        (self.agent_root / "skills" / "search.md").write_text("search skill", encoding="utf-8")
        (self.agent_root / "scripts" / "tool.py").write_text("print(1)", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def _sync(self, **kwargs):
        kwargs.setdefault("agent_root", str(self.agent_root))
        kwargs.setdefault("vault_dir", str(self.vault_dir))
        kwargs.setdefault("output_json", True)
        return sync_brain(**kwargs)

    def test_resolve_categories_defaults_to_all(self):
        self.assertEqual(resolve_categories(None), list(SYNC_CATEGORIES))
        self.assertEqual(resolve_categories([]), list(SYNC_CATEGORIES))

    def test_resolve_categories_parses_and_dedupes(self):
        self.assertEqual(resolve_categories(["memories,scripts"]), ["memories", "scripts"])
        self.assertEqual(resolve_categories(["Skills", "skills"]), ["skills"])

    def test_resolve_categories_rejects_unknown_and_empty(self):
        for bad in (["bogus"], [" , "], ["memories,bogus"]):
            with self.assertRaises(ValueError):
                resolve_categories(bad)

    def test_categories_restrict_what_is_mirrored(self):
        res = self._sync(categories=["memories"])
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["categories"], ["memories"])
        self.assertEqual(res["counts"]["memories"], 1)
        self.assertEqual(res["counts"]["skills"], 0)
        self.assertEqual(res["counts"]["scripts"], 0)
        self.assertEqual(res["counts"]["total"], 1)
        sync_dir = self.vault_dir / "_Agent_Sync"
        self.assertTrue((sync_dir / "memories" / "profile.md").exists())
        self.assertFalse((sync_dir / "skills").exists())

    def test_copied_and_skipped_are_tracked_separately(self):
        first = self._sync()
        self.assertEqual(first["counts"]["copied"], 3)
        self.assertEqual(first["counts"]["skipped"], 0)
        second = self._sync()
        self.assertEqual(second["counts"]["copied"], 0)
        self.assertEqual(second["counts"]["skipped"], 3)

    def test_dry_run_reports_prune_targets_without_deleting(self):
        stale = self.vault_dir / "_Agent_Sync" / "skills" / "stale.md"
        stale.parent.mkdir(parents=True)
        stale.write_text("old", encoding="utf-8")
        res = self._sync(dry_run=True, prune=True)
        self.assertEqual(res["pruned"], 1)
        self.assertEqual(res["pruned_files"], ["skills/stale.md"])
        self.assertTrue(stale.exists())

    def test_unknown_category_returns_error_not_traceback(self):
        res = self._sync(categories=["memories", "plugins"])
        self.assertEqual(res["status"], "error")
        self.assertIn("plugins", res["error"])
        self.assertEqual(res["counts"]["total"], 0)


if __name__ == "__main__":
    unittest.main()
