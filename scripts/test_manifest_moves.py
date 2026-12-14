#!/usr/bin/env python3
"""Tests for following moved pages in tests.yaml during the annotation refresh.

Run: python3 -m unittest discover -s scripts -p 'test_*.py'
"""
import pathlib
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import manifest_moves as mm  # noqa: E402


class AliasResolutionTests(unittest.TestCase):
    def test_page_url(self):
        self.assertEqual(mm.page_url("a/b/page.md"), "a/b/page/")
        self.assertEqual(mm.page_url("a/b/_index.md"), "a/b/")
        self.assertEqual(mm.page_url("_index.md"), "")

    def test_regular_page_resolves_against_its_folder(self):
        # security/rate-limit/local.md with `../rate-limit-http/`
        self.assertEqual(mm.resolve_alias("security/rate-limit/local.md", "../rate-limit-http/"),
                         "security/rate-limit-http/")
        # A bare alias names a page in the same folder.
        self.assertEqual(mm.resolve_alias("a/b/new.md", "old/"), "a/b/old/")

    def test_index_page_resolves_against_its_parent(self):
        self.assertEqual(mm.resolve_alias("a/b/_index.md", "old/"), "a/old/")

    def test_absolute_and_escaping_aliases_are_ignored(self):
        self.assertIsNone(mm.resolve_alias("a/page.md", "/agentgateway/latest/old/"))
        self.assertIsNone(mm.resolve_alias("a/page.md", "../../../old/"))


class FollowMovesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = pathlib.Path(self.tmp.name)
        self.repo = base / "site"
        root = self.repo / "content/docs/kubernetes/latest"
        pages = {
            "here.md": "",
            "security/rate-limit/local.md": "aliases:\n  - ../rate-limit-http/\n",
            "ops/upgrade/_index.md": "",
        }
        for rel, fm in pages.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(f"---\ntitle: x\n{fm}---\n", encoding="utf-8")
        (self.repo / "content/docs/kubernetes/main").mkdir(parents=True)
        (self.repo / "content/docs/kubernetes/main/only-main.md").write_text("---\ntitle: x\n---\n")
        self.product = base / "docs-tests/products/demo"
        self.manifest = self.product / "kubernetes/tests.yaml"
        self.manifest.parent.mkdir(parents=True)
        self.manifest.write_text(textwrap.dedent("""\
            version: 1
            skip:
            - page: gone.md
            scenarios:
              by-alias:
                before:
                - page: security/rate-limit-http.md
                  path: setup
                page: security/rate-limit-http.md
                path: by-alias
              by-rename:
                page: "ops/upgrade.md"
                path: by-rename
              unchanged:
                page: here.md
                path: unchanged
              not-yet-released:
                page: only-main.md
                path: x
            """), encoding="utf-8")
        self.renames = {
            "content/docs/kubernetes/latest/ops/upgrade.md": "content/docs/kubernetes/latest/ops/upgrade/_index.md",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def test_moves_are_rewritten_and_missing_pages_reported(self):
        results = mm.follow_manifest_moves(self.repo, self.product, self.renames)
        by_page = {r["page"]: r for r in results}
        self.assertEqual(set(by_page), {"gone.md", "security/rate-limit-http.md", "ops/upgrade.md"})
        self.assertEqual(by_page["security/rate-limit-http.md"]["how"], "alias")
        self.assertEqual(by_page["ops/upgrade.md"]["how"], "renamed")
        self.assertIsNone(by_page["gone.md"]["new"])

        text = self.manifest.read_text()
        self.assertEqual(text.count("page: security/rate-limit/local.md"), 2)
        self.assertIn('page: "ops/upgrade/_index.md"', text)
        self.assertIn("- page: gone.md", text)
        self.assertIn("page: only-main.md", text)

    def test_dry_run_writes_nothing(self):
        before = self.manifest.read_text()
        mm.follow_manifest_moves(self.repo, self.product, self.renames, dry_run=True)
        self.assertEqual(self.manifest.read_text(), before)


if __name__ == "__main__":
    unittest.main()
