#!/usr/bin/env python3
"""Tests for changed_block_coverage.

Run: python3 -m unittest discover -s scripts -p 'test_changed_block_coverage.py'

Fixture pages and a tiny scenario index, built in memory. The fixture copies
the shape of agentgateway/website#1661, the pull request this report was
written for: a visible curl changed its URL, the only test on the page was a
hidden check that repeated the old URL, and every check stayed green.

Stdlib unittest only, matching the other scripts here, and no network.
"""

import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import annotations as ann_lib  # noqa: E402
import changed_block_coverage as cbc  # noqa: E402

SRC = "assets/agw-docs/pages/demo.md"

BASE = """---
title: Demo
---

Apply the policy.

```yaml
kubectl apply -f - <<EOF
kind: Policy
metadata:
  name: guard
EOF
```

Send a request.

```sh
curl -v "$INGRESS_GW_ADDRESS/openai" -d '{}'
```

Example output:

```
< HTTP/1.1 403 Forbidden
```
"""

HEAD = (BASE.replace('"$INGRESS_GW_ADDRESS/openai"', '"$INGRESS_GW_ADDRESS/v1/chat/completions"')
        .replace("403 Forbidden", "403 Forbidden\n< content-length: 37"))

HIDDEN = """{{< doc-test paths="guard-run" >}}
YAMLTest -f - <<'EOF'
- http:
    url: "http://${INGRESS_GW_ADDRESS}:80/openai"
EOF
{{< /doc-test >}}"""


def annotated(text):
    """BASE with a tag on the manifest and a hidden check after it, as an annotation."""
    marked = text.replace("```yaml\n", '```yaml {paths="guard,guard-run"}\n', 1)
    marked = marked.replace("EOF\n```\n\nSend", "EOF\n```\n" + HIDDEN + "\n\nSend", 1)
    return ann_lib.to_annotation(SRC, ann_lib.parse(marked, preview=False), preview=False)


def index(functional=True):
    idx = cbc.TestIndex()
    key = ("source", SRC[len("assets/"):])
    idx.keys.add(key)
    idx.schema.add((key, "guard"))
    if functional:
        idx.functional.add((key, "guard-run"))
    return idx


class ChangedBlocks(unittest.TestCase):
    def test_only_edited_blocks_are_reported(self):
        rep = cbc.analyze_page(BASE, HEAD, SRC, None, None, index())
        self.assertEqual([b.kind for b in rep.blocks], ["command", "output"])
        self.assertTrue(all(not b.new for b in rep.blocks))

    def test_unchanged_page_reports_nothing(self):
        rep = cbc.analyze_page(BASE, BASE, SRC, None, None, index())
        self.assertEqual(rep.blocks, [])

    def test_added_block_is_new(self):
        head = BASE + "\n```sh\nkubectl get pods\n```\n"
        rep = cbc.analyze_page(BASE, head, SRC, None, None, index())
        self.assertEqual(len(rep.blocks), 1)
        self.assertTrue(rep.blocks[0].new)

    def test_line_points_at_the_fence(self):
        rep = cbc.analyze_page(BASE, HEAD, SRC, None, None, index())
        line = rep.blocks[0].line
        self.assertTrue(HEAD.split("\n")[line - 1].startswith("```sh"))


class Coverage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.afile = pathlib.Path(self.tmp.name) / "demo.md.yaml"
        self.ann = annotated(BASE)

    def tearDown(self):
        self.tmp.cleanup()

    def test_untagged_curl_is_not_tested_and_flagged(self):
        rep = cbc.analyze_page(BASE, HEAD, SRC, self.ann, self.afile, index())
        self.assertTrue(rep.tested)
        curl = rep.blocks[0]
        self.assertEqual(curl.status, cbc.NOT_TESTED)
        self.assertTrue(cbc.flagged(curl))

    def test_output_block_is_never_flagged(self):
        rep = cbc.analyze_page(BASE, HEAD, SRC, self.ann, self.afile, index())
        self.assertFalse(cbc.flagged(rep.blocks[1]))

    def test_edited_tagged_manifest_runs(self):
        head = BASE.replace("name: guard", "name: guard2")
        rep = cbc.analyze_page(BASE, head, SRC, self.ann, self.afile, index())
        self.assertEqual(rep.blocks[0].status, cbc.RUNS)
        self.assertEqual(rep.blocks[0].paths, "guard,guard-run")

    def test_schema_only_tag(self):
        head = BASE.replace("name: guard", "name: guard2")
        rep = cbc.analyze_page(BASE, head, SRC, self.ann, self.afile, index(functional=False))
        self.assertEqual(rep.blocks[0].status, cbc.SCHEMA_ONLY)

    def test_hidden_check_with_removed_url_is_stale(self):
        rep = cbc.analyze_page(BASE, HEAD, SRC, self.ann, self.afile, index())
        self.assertEqual(len(rep.stale), 1)
        self.assertEqual(rep.stale[0].check, "guard-run")
        self.assertEqual(rep.stale[0].tokens, ["/openai"])

    def test_no_stale_hint_when_value_kept(self):
        head = BASE.replace("-d '{}'", "-d '{\"a\":1}'")
        rep = cbc.analyze_page(BASE, head, SRC, self.ann, self.afile, index())
        self.assertEqual(rep.stale, [])

    def test_page_without_scenarios_is_untested(self):
        rep = cbc.analyze_page(BASE, HEAD, SRC, self.ann, self.afile, cbc.TestIndex())
        self.assertFalse(rep.tested)


class Tokens(unittest.TestCase):
    def test_url_paths_after_host_or_variable(self):
        self.assertIn("/openai", cbc.tokens(['curl "$INGRESS_GW_ADDRESS/openai"']))
        self.assertIn("/openai", cbc.tokens(["curl http://localhost:8080/openai"]))

    def test_noise_dropped(self):
        self.assertNotIn("content-type", cbc.tokens(["-H content-type:application/json"]))


class Index(unittest.TestCase):
    def test_load_tests_types_and_prerequisites(self):
        with tempfile.TemporaryDirectory() as d:
            mode = pathlib.Path(d) / "kubernetes"
            mode.mkdir()
            (mode / "tests.yaml").write_text("""
mode: kubernetes
prerequisites:
  gateway: {page: documentation/setup/gateway.md, path: all}
scenarios:
  a:
    type: schema
    source: x/a.md
    path: one
  b:
    needs: [gateway]
    before:
    - {source: x/setup.md, path: setup}
    source: x/b.md
    path: two,three
""")
            idx = cbc.load_tests(pathlib.Path(d))
        self.assertIn((("source", "x/a.md"), "one"), idx.schema)
        self.assertNotIn((("source", "x/a.md"), "one"), idx.functional)
        self.assertIn((("source", "x/b.md"), "three"), idx.functional)   # no type = functional
        self.assertIn((("source", "x/setup.md"), "setup"), idx.functional)
        self.assertNotIn((("source", "x/setup.md"), "setup"), idx.schema)
        self.assertIn((("page", "kubernetes", "documentation/setup/gateway.md"), "all"), idx.functional)

    def test_page_keys(self):
        self.assertEqual(cbc.page_keys("assets/a/b.md"), [("source", "a/b.md")])
        self.assertEqual(cbc.page_keys("content/docs/kubernetes/latest/x/y.md"),
                         [("page", "kubernetes", "x/y.md")])


if __name__ == "__main__":
    unittest.main()
