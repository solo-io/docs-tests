#!/usr/bin/env python3
"""Tests for the warning about manifest refs that resolve in no version root.

Run: python3 -m unittest discover -s scripts -p 'test_*.py'

A scenario whose page is missing from one version root is skipped there, which
is normal: the page was added after that release. When the page is missing
from EVERY tested root, it moved or was deleted, and the scenario quietly
stopped running. On 2026-12-11, 22 enterprise agentgateway functional
scenarios had been dropped that way for a month while coverage read 98%.
"""
import contextlib
import io
import pathlib
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import doc_test_run as d  # noqa: E402

try:
    import yaml  # noqa: F401
except ModuleNotFoundError:  # pragma: no cover
    yaml = None


@unittest.skipIf(yaml is None, "PyYAML is required")
class StaleRefTests(unittest.TestCase):
    def setUp(self):
        d._STALE_REFS_WARNED.clear()
        self.tmp = tempfile.TemporaryDirectory()
        base = pathlib.Path(self.tmp.name)
        self.repo = base / "site"
        self.docs_tests = base / "docs-tests"
        # `new.md` is only in main: added after the latest release.
        for page in ("latest/here.md", "main/here.md", "main/new.md"):
            p = self.repo / "content/docs/kubernetes" / page
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("---\ntitle: x\n---\n", encoding="utf-8")
        self.manifest = self.docs_tests / "products/demo/kubernetes/tests.yaml"
        self.manifest.parent.mkdir(parents=True)
        self.manifest.write_text(textwrap.dedent("""\
            version: 1
            scenarios:
              present:
                page: here.md
                path: present
              only-in-main:
                page: new.md
                path: only-in-main
              moved:
                page: old/moved.md
                path: moved
              moved-before:
                before:
                - page: old/setup.md
                  path: setup
                page: here.md
                path: moved-before
            skip:
            - page: here.md
            - page: old/index.md
            """), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _warnings(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            d.build_test_cases_from_manifests(self.repo, self.docs_tests, self.repo / "out")
            # Discovery runs twice in a real run; the warning appears once.
            d.build_test_cases_from_manifests(self.repo, self.docs_tests, self.repo / "out")
        return [l for l in err.getvalue().splitlines() if l.startswith("::warning")]

    def test_refs_missing_from_every_root_warn_once(self):
        warnings = self._warnings()
        self.assertEqual(len(warnings), 3, warnings)
        joined = "\n".join(warnings)
        self.assertIn("scenario 'moved': page 'old/moved.md'", joined)
        self.assertIn("scenario 'moved-before': page 'old/setup.md'", joined)
        self.assertIn("skip: page 'old/index.md'", joined)
        self.assertIn("file=products/demo/kubernetes/tests.yaml", joined)

    def test_a_page_missing_from_one_root_only_does_not_warn(self):
        self.assertNotIn("new.md", "\n".join(self._warnings()))


if __name__ == "__main__":
    unittest.main()
