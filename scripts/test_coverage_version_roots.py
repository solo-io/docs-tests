#!/usr/bin/env python3
"""Tests for the coverage count on sites that do not use content/docs/.

Run: python3 -m unittest discover -s scripts -p 'test_*.py'

The docs hub keeps enterprise kgateway at content/en/kgateway/<version>/ and
enterprise agentgateway at content/en/agentgateway/<mode>/<version>/. The
count only knew content/docs/<mode>/{latest,main}/, so the hub's total was 0
and its Slack post had no coverage line. The runner now counts the trees the
manifests name and writes their labels into the report as `version_roots`.
"""
import pathlib
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import doc_test_run as d  # noqa: E402
import merge_test_results  # noqa: E402
import report_summary as r  # noqa: E402

try:
    import yaml  # noqa: F401
except ModuleNotFoundError:  # pragma: no cover
    yaml = None

HUB_ROOTS = {
    "content/en/kgateway/2.4.x": "kgateway/2.4.x",
    "content/en/agentgateway/kubernetes/latest": "agentgateway/kubernetes/latest",
}


class VersionLabelTests(unittest.TestCase):
    def test_deepest_root_wins(self):
        roots = {"content/en/kgateway": "kgateway", **HUB_ROOTS}
        self.assertEqual(d.version_label("content/en/kgateway/2.4.x/about/overview.md", roots), "kgateway/2.4.x")

    def test_a_sibling_folder_with_the_same_prefix_is_not_matched(self):
        self.assertEqual(d.version_label("content/en/kgateway/2.4.xyz/page.md", HUB_ROOTS), "")

    def test_outside_every_root(self):
        self.assertEqual(d.version_label("content/en/kgateway/2.3.x/page.md", HUB_ROOTS), "")


@unittest.skipIf(yaml is None, "PyYAML is required")
class ManifestVersionRootsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = pathlib.Path(self.tmp.name)
        self.repo = base / "site"
        self.docs_tests = base / "docs-tests"
        for page in ("2.4.x/a.md", "2.4.x/b.md", "2.3.x/old.md"):
            p = self.repo / "content/en/kgateway" / page
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("---\ntitle: x\n---\n", encoding="utf-8")
        manifest = self.docs_tests / "products/kgateway-enterprise/envoy/tests.yaml"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(textwrap.dedent("""\
            version: 1
            mode: envoy
            content_root: content/en/kgateway/{version}
            versions:
            - 2.4.x
            scenarios: {}
            skip:
            - page: a.md
            """), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_roots_come_from_the_manifest(self):
        self.assertEqual(
            d.manifest_version_roots(self.repo, self.docs_tests),
            {"content/en/kgateway/2.4.x": "kgateway/2.4.x"},
        )

    def test_hub_pages_are_counted_and_frozen_trees_are_not(self):
        _, tested, by_version, total = d.build_test_cases(
            self.repo, "content/en/kgateway/**/*.md", pathlib.Path(self.tmp.name) / "gen",
            docs_tests_root=self.docs_tests,
        )
        self.assertEqual(total, 2)
        self.assertEqual(by_version, {"kgateway/2.4.x": 2})
        self.assertEqual(tested, ["content/en/kgateway/2.4.x/a.md"])


class SummaryTests(unittest.TestCase):
    TESTED = ["content/en/kgateway/2.4.x/a.md", "content/en/kgateway/2.4.x/b.md"]

    def test_slack_coverage_line_for_the_hub(self):
        text = r._coverage_slack_text(self.TESTED, {"kgateway/2.4.x": 4}, 4, HUB_ROOTS)
        self.assertIn("2 / 4 pages tested (50%)", text)
        self.assertIn("`kgateway/2.4.x`: 2/4 (50%)", text)

    def test_oss_layout_needs_no_roots(self):
        tested = ["content/docs/kubernetes/main/a.md"]
        text = r._coverage_slack_text(tested, {"kubernetes/main": 2}, 2)
        self.assertIn("1 / 2 pages tested (50%)", text)

    def test_no_total_means_no_coverage_line(self):
        self.assertIsNone(r._coverage_slack_text(self.TESTED, {}, 0, HUB_ROOTS))


@unittest.skipIf(yaml is None, "PyYAML is required")
class MergeTests(unittest.TestCase):
    def test_version_roots_survive_the_merge(self):
        import yaml as y
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            for i in (1, 2):
                shard = base / f"in/test-result-{i}-a1/test-results.yaml"
                shard.parent.mkdir(parents=True)
                shard.write_text(y.safe_dump({
                    "tested_documents": [f"content/en/kgateway/2.4.x/{i}.md"],
                    "total_documents": 3,
                    "total_documents_by_version": {"kgateway/2.4.x": 3},
                    "tests": {},
                    "version_roots": {"content/en/kgateway/2.4.x": "kgateway/2.4.x"},
                }), encoding="utf-8")
            merge_test_results.merge(base / "in", base / "merged.yaml")
            merged = y.safe_load((base / "merged.yaml").read_text(encoding="utf-8"))
        self.assertEqual(merged["version_roots"], {"content/en/kgateway/2.4.x": "kgateway/2.4.x"})
        text = r._coverage_slack_text(merged["tested_documents"], merged["total_documents_by_version"],
                                      merged["total_documents"], merged["version_roots"])
        self.assertIn("2 / 3 pages tested (66%)", text)


if __name__ == "__main__":
    unittest.main()
