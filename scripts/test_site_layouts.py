#!/usr/bin/env python3
"""Sites that are not agentgateway resolve their version tree and page links.

kgateway lays its docs out as content/docs/envoy/<version>/ and keeps shared
page bodies in assets/kgw-docs/pages/. Both used to be agentgateway-only:
the version came from a `kubernetes|standalone` pattern, so every kgateway
script fell back to the --version default (2.2.x) and installed 2.2.9 for
latest and main alike; and link targets were looked up only under
assets/agw-docs/pages/.
"""
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import doc_test_extract  # noqa: E402
import doc_test_run  # noqa: E402


class InferVersionTest(unittest.TestCase):
    def infer(self, *files):
        return doc_test_run.infer_version_from_sources([{"file": f} for f in files], "2.2.x")

    def test_agentgateway_modes_unchanged(self):
        self.assertEqual(self.infer("content/docs/kubernetes/latest/install/helm.md"), "latest")
        self.assertEqual(self.infer("content/docs/standalone/main/configuration/backends.md"), "main")
        # The hub layout carries the product before the mode.
        self.assertEqual(
            self.infer("content/en/agentgateway/kubernetes/latest/documentation/x.md"), "latest"
        )

    def test_other_modes_use_the_docs_layout(self):
        self.assertEqual(self.infer("content/docs/envoy/latest/quickstart.md"), "latest")
        self.assertEqual(self.infer("content/docs/envoy/main/install/sample-app.md"), "main")

    def test_named_mode_wins_over_layout(self):
        # A chain that mixes layouts keeps the old answer when one source matches it.
        self.assertEqual(
            self.infer("content/docs/envoy/main/a.md", "content/docs/kubernetes/latest/b.md"), "latest"
        )

    def test_no_version_falls_back(self):
        self.assertEqual(self.infer("assets/kgw-docs/pages/a.md"), "2.2.x")


class PageRootsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        page = self.root / "assets/kgw-docs/pages/traffic-management/direct-response.md"
        page.parent.mkdir(parents=True)
        page.write_text("body\n")
        self.page = page
        main = self.root / "content/docs/envoy/latest/traffic-management/direct-response.md"
        main.parent.mkdir(parents=True)
        main.write_text('---\ntitle: x\n---\n{{< reuse "kgw-docs/pages/traffic-management/direct-response.md" >}}\n')
        self.extractor = doc_test_extract.Extractor(
            self.root,
            {
                "name": "t",
                "main_file": "content/docs/envoy/latest/traffic-management/direct-response.md",
                "context": {"version": "latest", "product": "kubernetes"},
                "sources": [],
            },
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_route_for_a_kgw_docs_page(self):
        self.assertEqual(
            self.extractor._route_for_file(self.page), "/traffic-management/direct-response/"
        )

    def test_link_target_finds_a_kgw_docs_page(self):
        self.assertEqual(
            self.extractor._find_by_route_like_target("/traffic-management/direct-response/"),
            self.page.resolve(),
        )


class TreeKeyTest(unittest.TestCase):
    """Page totals and the untested-page list find tested trees through the
    manifests' content_root, not only content/docs/<mode>/<version>/. Before,
    kagent (content/kagent/{version}) and the hub (content/en/...) counted 0."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dt = pathlib.Path(self.tmp.name)
        for product, mode, root in (
            ("kagent", "kubernetes", "content/kagent/{version}"),
            ("agw-hub", "kubernetes", "content/en/agentgateway"),
            ("kgw", "envoy", None),
        ):
            m = self.dt / "products" / product / mode / "tests.yaml"
            m.parent.mkdir(parents=True)
            head = f"content_root: {root}\n" if root else ""
            m.write_text(head + "scenarios:\n  x:\n    type: schema\n    page: x.md\n    path: all\n")
        self.roots = doc_test_run.manifest_tree_roots(self.dt, self.dt)

    def tearDown(self):
        self.tmp.cleanup()

    def key(self, rel):
        return doc_test_run.tested_tree_key(rel, self.roots)

    def test_version_placeholder_root(self):
        self.assertEqual(self.key("content/kagent/latest/setup/installation.md"), "kagent/latest")
        self.assertEqual(self.key("content/kagent/main/agents/x.md"), "kagent/main")

    def test_mode_folder_root(self):
        self.assertEqual(self.key("content/en/agentgateway/kubernetes/main/a.md"), "kubernetes/main")

    def test_docs_layout_unchanged(self):
        self.assertEqual(self.key("content/docs/envoy/latest/quickstart.md"), "envoy/latest")

    def test_frozen_and_unknown_trees_are_left_out(self):
        self.assertIsNone(self.key("content/kagent/0.x/setup/installation.md"))
        self.assertIsNone(self.key("content/kmcp/reference/cli/x.md"))
        self.assertIsNone(self.key("content/docs/envoy/2.3.x/quickstart.md"))


if __name__ == "__main__":
    unittest.main()
