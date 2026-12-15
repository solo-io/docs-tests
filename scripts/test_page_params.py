#!/usr/bin/env python3
"""`{{< param name >}}` renders from the page's front matter, as Hugo does.

A shared asset reused by thin wrapper pages can read a value from each
wrapper's front matter, such as the agentgateway AI assistant page's
`--skill {{< param skillName >}}`. Without this, the shortcode reached the
test script verbatim, and the shell read `<` as a redirect.
"""
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from doc_test_extract import Extractor  # noqa: E402


class PageParamTests(unittest.TestCase):
    def test_front_matter_parses(self):
        raw = "---\ntitle: T\nskillName: agw-k8s\n---\n\nbody\n"
        self.assertEqual(Extractor._front_matter(raw), {"title": "T", "skillName": "agw-k8s"})

    def test_no_front_matter(self):
        self.assertEqual(Extractor._front_matter("no front matter\n"), {})

    def test_bad_front_matter(self):
        self.assertEqual(Extractor._front_matter("---\n: [\n---\n"), {})

    def test_top_level_value(self):
        text = "npx skills add x --skill {{< param skillName >}} --agent codex"
        self.assertEqual(Extractor._resolve_page_params(text, {"skillName": "agw-k8s"}),
                         "npx skills add x --skill agw-k8s --agent codex")

    def test_quoted_name_percent_form_and_case(self):
        text = '{{% param "SKILLNAME" %}}'
        self.assertEqual(Extractor._resolve_page_params(text, {"skillName": "a"}), "a")

    def test_params_key_and_dotted_name(self):
        fm = {"params": {"skill": {"name": "b"}}}
        self.assertEqual(Extractor._resolve_page_params("{{< param skill.name >}}", fm), "b")

    def test_unknown_name_stays(self):
        text = "{{< param siteOnly >}}"
        self.assertEqual(Extractor._resolve_page_params(text, {"skillName": "a"}), text)

    def test_wrapper_page_reusing_an_asset(self):
        root = pathlib.Path(tempfile.mkdtemp())
        (root / "assets" / "pages").mkdir(parents=True)
        (root / "assets" / "pages" / "shared.md").write_text(
            "```sh\nnpx skills add x --skill {{< param skillName >}} --project -y\n```\n")
        page = root / "content" / "page.md"
        page.parent.mkdir(parents=True)
        page.write_text('---\ntitle: P\nskillName: agw-k8s\n---\n\n{{< reuse "pages/shared.md" >}}\n')
        ex = Extractor(repo_root=root, definition={"main_file": "content/page.md", "sources": [],
                                                   "context": {"product": "kubernetes", "version": "latest"}})
        self.assertIn("--skill agw-k8s --project -y", ex.process_file(page).expanded_text)


if __name__ == "__main__":
    unittest.main()
