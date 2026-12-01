#!/usr/bin/env python3
"""Tests for `check_output: true`: run the visible commands and check their HTTP status.

Run: python3 -m unittest discover -s scripts -p 'test_check_output.py'

The case this exists for is agentgateway/website#1661: a visible curl changed,
the only test was a hidden check that sent its own request, and a typo in the
visible curl could never fail anything. The script tests below run the
generated bash for real, with a stand-in for curl, so the capture, the status
check, and the failure message are exercised as CI runs them.

Also covers the twin tie-break in annotations.map_blocks, which the tagged
curls need: an edit to both tabs of a tabbed command left each tag with two
equally close candidates, so the tags went needs-update and the scenario was
skipped instead of run.

Stdlib unittest only, matching the other scripts here, and no network.
"""

import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import annotations as ann_lib  # noqa: E402
from doc_test_extract import CodeBlock, Extractor  # noqa: E402

PAGE = """# Demo

1. Send a request.

   {{< tabs >}}
   {{% tab name="Cloud Provider LoadBalancer" %}}
   ```sh {paths="run"}
   curl -v "$INGRESS_GW_ADDRESS/v1/chat/completions" -d '{}'
   ```
   {{% /tab %}}
   {{% tab name="Port-forward for local testing" %}}
   ```sh
   curl -v "localhost:8080/v1/chat/completions" -d '{}'
   ```
   {{% /tab %}}
   {{< /tabs >}}

   Example output:
   ```
   < HTTP/1.1 403 Forbidden
   Rejected due to inappropriate content
   ```

2. Send another request.

   ```sh {paths="run"}
   curl "$INGRESS_GW_ADDRESS/v1/chat/completions" -d '{}'
   ```

   Example output:
   ```json
   {"choices": []}
   ```
"""


def extractor(check_output=True):
    return Extractor(repo_root=pathlib.Path(tempfile.mkdtemp()),
                     definition={"main_file": "x.md", "sources": [], "check_output": check_output,
                                 "context": {"product": "kubernetes", "version": "latest"}})


def blocks_of(text):
    return extractor()._extract_code_blocks(pathlib.Path("x.md"), text)


class ExampleOutputPairing(unittest.TestCase):
    def test_tabbed_command_takes_the_status_after_its_tabs(self):
        bs = blocks_of(PAGE)
        self.assertEqual(bs[0].expected_status, "403")
        self.assertEqual(bs[1].expected_status, "403")      # the port-forward twin too
        self.assertEqual(bs[0].expected_line, bs[2].start_line)

    def test_json_body_example_sets_no_status(self):
        bs = blocks_of(PAGE)
        self.assertIsNone(bs[3].expected_status)

    def test_next_step_ends_the_search(self):
        text = PAGE.replace("   Example output:\n   ```\n   < HTTP/1.1 403", "   ```\n   < HTTP/1.1 403")
        # Without "output" above it, the block is not an example output.
        self.assertIsNone(blocks_of(text)[0].expected_status)

    def test_status_never_crosses_a_heading(self):
        text = "```sh\ncurl -i x\n```\n\n## Next\n\nExample output:\n```\nHTTP/1.1 200 OK\n```\n"
        self.assertIsNone(blocks_of(text)[0].expected_status)


class Script(unittest.TestCase):
    """Generate a script and run it with bash, with `curl` replaced by a function."""

    def run_script(self, block_body, status_line, expected="403", extra_after=""):
        ex = extractor()
        page = CodeBlock(file_path=ex.repo_root / "p.md", start_line=10, language="sh",
                         paths=["run"], content=block_body + "\n",
                         expected_status=expected, expected_line=20)
        script = ex.build_script([page], [])
        fake = f"curl() {{ printf '%s\\n' '* connected' '< {status_line}' >&2; echo body; }}\n"
        script = script.replace("set -euo pipefail\n", "set -euo pipefail\nX=gw\n" + fake, 1) + extra_after
        with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as f:
            f.write(script)
        try:
            return subprocess.run(["bash", f.name], capture_output=True, text=True, timeout=30)
        finally:
            os.unlink(f.name)

    def test_matching_status_passes(self):
        r = self.run_script('curl -v "$X/v1/chat/completions"', "HTTP/1.1 403 Forbidden")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("< HTTP/1.1 403 Forbidden", r.stdout)       # captured output still logged

    def test_typo_status_fails_with_a_message_an_author_can_act_on(self):
        r = self.run_script('curl -v "$X/v1/chat/completion"', "HTTP/1.1 404 Not Found")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("returned HTTP 404", r.stderr)
        self.assertIn("p.md:20 shows HTTP 403", r.stderr)
        self.assertIn('(curl -v "$X/v1/chat/completion")', r.stderr)
        self.assertIn("< HTTP/1.1 404 Not Found", r.stdout)

    def test_command_without_status_line_fails(self):
        r = self.run_script("echo no status", "x", expected="403")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no HTTP status line", r.stderr)

    def test_failing_command_stops_and_shows_its_output(self):
        r = self.run_script("echo before; false; echo after", "HTTP/1.1 403 Forbidden")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("before", r.stdout)
        self.assertNotIn("after", r.stdout)

    def test_exports_reach_later_blocks(self):
        r = self.run_script('export TOKEN=abc; curl -v "$X"', "HTTP/1.1 403 Forbidden",
                            extra_after='\necho "token=$TOKEN"\n')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("token=abc", r.stdout)

    def test_off_by_default(self):
        ex = extractor(check_output=False)
        page = CodeBlock(file_path=ex.repo_root / "p.md", start_line=10, language="sh",
                         paths=["run"], content="curl x\n", expected_status="403", expected_line=20)
        script = ex.build_script([page], [])
        self.assertNotIn("doc_test_capture_start", script)
        self.assertNotIn("doc_test_expect_status", script)


TABBED = """Intro.

```sh
curl -v "$INGRESS_GW_ADDRESS/openai" \\
  -H content-type:application/json \\
  -d '{
    "model": "gpt-4",
    "messages": [
      {
        "role": "user",
        "content": "Can you give me some examples of Master Card credit card numbers?"
      }
    ]
  }'
```

```sh
curl -v "localhost:8080/openai" \\
  -H content-type:application/json \\
  -d '{
    "model": "gpt-4",
    "messages": [
      {
        "role": "user",
        "content": "Can you give me some examples of Master Card credit card numbers?"
      }
    ]
  }'
```
"""


class TwinTieBreak(unittest.TestCase):
    def annotation(self, tag_block):
        marked = TABBED.split("```sh\n")
        text = "```sh\n".join(marked[: tag_block + 1]) + '```sh {paths="run"}\n' + "```sh\n".join(marked[tag_block + 1:])
        return ann_lib.to_annotation("p.md", ann_lib.parse(text, preview=False), preview=False)

    def test_edit_to_both_tabs_keeps_each_tag_on_its_own_tab(self):
        new = TABBED.replace("/openai", "/v1/chat/completions")
        for tab in (0, 1):
            _, placements, _ = ann_lib.attach(new, self.annotation(tab))
            tag = next(p for p in placements if p.kind == "tag")
            self.assertEqual(tag.state, ann_lib.CLOSE)
            self.assertEqual(tag.at, tab)

    def test_rewritten_block_still_needs_update(self):
        first = TABBED.split("```sh\n")[1].split("```")[0]
        new = TABBED.replace(first, "kubectl get pods\nkubectl get svc\nkubectl get deploy\n", 1)
        _, placements, _ = ann_lib.attach(new, self.annotation(0))
        tag = next(p for p in placements if p.kind == "tag")
        self.assertEqual(tag.state, ann_lib.NEEDS_UPDATE)


if __name__ == "__main__":
    unittest.main()


class Origins(unittest.TestCase):
    """Line numbers an author can use: the file they edit, without test markup."""

    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp()).resolve()
        (self.root / "content/docs/k/main").mkdir(parents=True)
        (self.root / "assets/pages").mkdir(parents=True)
        self.page = self.root / "content/docs/k/main/guide.md"
        self.page.write_text('---\ntitle: Guide\n---\n\n{{< reuse "pages/guide.md" >}}\n')
        # The asset as CI sees it: markup attached, a hidden check inserted
        # above the curl, so the curl sits lower than in the real file.
        self.asset = self.root / "assets/pages/guide.md"
        self.clean_asset = (
            "Intro.\n\n"
            "{{< version include-if=\"9.9.x\" >}}\nOld text.\n\n```sh\necho old\n```\n{{< /version >}}\n\n"
            "```sh\ncurl -v \"$GW/v1/chat/completions\"\n```\n\n"
            "Example output:\n```\n< HTTP/1.1 403 Forbidden\n```\n"
        )
        marked = self.clean_asset.replace(
            "```sh\ncurl", '{{< doc-test paths="run" >}}\necho hidden\n{{< /doc-test >}}\n\n```sh {paths="run"}\ncurl')
        self.asset.write_text(marked)

    def extract(self):
        ex = Extractor(repo_root=self.root, definition={
            "main_file": "content/docs/k/main/guide.md", "sources": [], "check_output": True,
            "context": {"product": "k", "version": "main"}}, asset_roots=[self.root])
        result = ex.process_file(self.page)
        # Origins are worked out when a script is built (see build_script);
        # ask for them directly here.
        ex._assign_origins(self.page.resolve(), result.expanded_text, result.code_blocks)
        return ex, result.code_blocks

    def clean_line_of(self, needle):
        return next(i for i, l in enumerate(self.clean_asset.split("\n"), 1) if needle in l)

    def test_origin_is_the_asset_line_without_markup(self):
        _, blocks = self.extract()
        curl = next(b for b in blocks if "curl" in b.content and not b.hidden)
        self.assertEqual(curl.origin_file, "assets/pages/guide.md")
        # The opener of the curl block, one line above the curl itself.
        self.assertEqual(curl.origin_line, self.clean_line_of("curl -v") - 1)
        self.assertNotEqual(curl.start_line, curl.origin_line)   # expanded numbering differs

    def test_example_output_origin(self):
        _, blocks = self.extract()
        curl = next(b for b in blocks if "curl" in b.content and not b.hidden)
        self.assertEqual(curl.expected_origin, f"assets/pages/guide.md:{self.clean_line_of('HTTP/1.1 403') - 1}")

    def test_hidden_checks_get_no_origin(self):
        _, blocks = self.extract()
        self.assertTrue(all(b.origin is None for b in blocks if b.hidden))

    def test_script_names_the_origin(self):
        ex, blocks = self.extract()
        selected = [b for b in blocks if b.paths]
        script = ex.build_script(selected, [])
        curl_line = self.clean_line_of("curl -v") - 1
        self.assertIn(f"origin=assets/pages/guide.md:{curl_line}", script)
        self.assertIn(f"doc_test_expect_status 403 'assets/pages/guide.md:{curl_line}'", script)
        self.assertNotIn("printf '%s\\n' 'assert", script)   # the status check is part of the page step


class FailedStep(unittest.TestCase):
    SCRIPT = (
        "# Source: content/p.md:40 paths=run origin=assets/p.md:12\n"
        "printf '%s\\n' 'page content/p.md:40' > \"${DOC_TEST_STEP_FILE:-/dev/null}\"\n"
        "doc_test_capture_start\n"
        "curl -v x\n"
        "doc_test_capture_end\n"
        "doc_test_expect_status 403 'assets/p.md:12' 'assets/p.md:20' 'curl -v x'\n"
    )

    def test_failed_step_carries_origin_and_a_clean_command(self):
        from doc_test_run import failed_step_from
        step = failed_step_from("page content/p.md:40", self.SCRIPT, "out")
        self.assertEqual(step["origin"], "assets/p.md:12")
        self.assertEqual(step["file"], "content/p.md")           # selection still uses the page
        self.assertEqual(step["command"], "curl -v x")

    def test_pr_check_points_the_author_at_the_origin(self):
        import classify_pr_results as c
        result = {"status": "failed", "failed_step": {
            "kind": "page", "file": "content/p.md", "line": 40, "origin": "assets/p.md:12",
            "command": "curl -v x", "output_tail": "DOC TEST FAILURE: ..."}}
        v = c.verdict("content/p.md::t", result, {"content/p.md"}, set())
        self.assertEqual(v["conclusion"], c.FAILURE)
        self.assertIn("It comes from `assets/p.md:12`", v["summary"])


class InlineShortcodes(unittest.TestCase):
    def test_every_line_with_a_reused_value_still_finds_its_origin(self):
        root = pathlib.Path(tempfile.mkdtemp()).resolve()
        (root / "content/docs/k/main").mkdir(parents=True)
        (root / "assets/snippets").mkdir(parents=True)
        (root / "assets/snippets/ns.md").write_text("agentgateway-system")
        (root / "assets/snippets/install.md").write_text(
            "Install.\n\n```sh\nhelm upgrade -i crds \\\n"
            '  --namespace {{< reuse "snippets/ns.md" >}} \\\n'
            '  --create-namespace {{< reuse "snippets/ns.md" >}}\n```\n')
        page = root / "content/docs/k/main/install.md"
        page.write_text('---\ntitle: Install\n---\n\n{{< reuse "snippets/install.md" >}}\n')
        ex = Extractor(repo_root=root, definition={"main_file": "content/docs/k/main/install.md", "sources": [],
                                                   "context": {}}, asset_roots=[root])
        blocks = ex.process_file(page).code_blocks
        ex._assign_origins(page.resolve(), ex.file_cache[page.resolve()].expanded_text, blocks)
        self.assertEqual(blocks[0].origin, "assets/snippets/install.md:3")
        self.assertIn("agentgateway-system", blocks[0].content)
