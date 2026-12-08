#!/usr/bin/env python3
"""Skipped pages that gained steps become functional candidates.

Run: python3 -m unittest discover -s scripts -p 'test_*.py'

A page is often skipped while it has nothing to test, such as a concept page.
If steps are added later, the skip would hide them for good. So a skipped page
with commands and no `reason:` goes to the fixer like a new page: it drafts a
functional test, which replaces the skip, or declines and writes the reason.
"""
import pathlib
import sys
import tempfile
import textwrap
import unittest

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import candidate_manifest as M  # noqa: E402
import doc_test_type_check as TC  # noqa: E402
import list_functional_candidates as L  # noqa: E402

STEPS = textwrap.dedent("""\
    ---
    title: t
    ---
    Run the tool.

    ```sh
    agctl config dump
    ```
    """)
PROSE = "---\ntitle: t\n---\nJust words.\n"

MANIFEST = textwrap.dedent("""\
    version: 1
    mode: kubernetes
    prerequisites:
      gateway:
        page: setup/gateway.md
        path: all
    # Pages with deliberately no test.
    skip:
    - page: about.md
    - page: gained-steps.md
    - page: needs-cloud.md
      reason: "Needs a GKE cluster."
    scenarios:
      alpha:
        type: schema
        page: alpha.md
        path: all
      zebra:
        type: schema
        page: zebra.md
        path: all
    """)

REL = "products/demo/kubernetes/tests.yaml"


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = pathlib.Path(self.tmp.name)
        self.repo = base / "site"
        self.dt = base / "docs-tests"
        for version in ("latest", "main"):
            for page, body in (("about.md", PROSE), ("gained-steps.md", STEPS), ("needs-cloud.md", STEPS)):
                p = self.repo / f"content/docs/kubernetes/{version}/{page}"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(body, encoding="utf-8")
        self.manifest = self.dt / REL
        self.manifest.parent.mkdir(parents=True)
        self.manifest.write_text(MANIFEST, encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def data(self):
        return yaml.safe_load(self.manifest.read_text(encoding="utf-8"))


class TypeCheckTests(Fixture):
    def test_a_reason_silences_the_warning(self):
        findings = TC.check_manifest(self.repo, self.manifest, "kubernetes", self.data(), {}, self.dt)
        flagged = [next(iter(f.ref.values())) for f in findings if f.kind == "could-be-functional"]
        self.assertEqual(flagged, ["gained-steps.md"])


class CandidateListTests(Fixture):
    def test_only_the_skipped_page_with_steps_and_no_reason(self):
        rows = L.candidates(self.repo, self.dt, "demo", {})
        self.assertEqual([r["page"] for r in rows], ["content/docs/kubernetes/latest/gained-steps.md"])
        cand = rows[0]["candidate"]
        self.assertEqual(cand["skip"], {"page": "gained-steps.md"})
        self.assertEqual(cand["scenario"], "gained-steps-functional")
        self.assertEqual(rows[0]["key"],
                         "content/docs/kubernetes/latest/gained-steps.md::gained-steps-functional::functional")

    def test_the_new_name_never_takes_an_existing_one(self):
        self.assertEqual(L.functional_key({"page": "x/_index.md"}, {"x-functional"}), "x-functional-2")


class ManifestEditTests(Fixture):
    KEY = "content/docs/kubernetes/latest/gained-steps.md::gained-steps-functional::functional"
    CANDIDATES = [{"key": KEY, "candidate": {"manifest": REL, "scenario": "gained-steps-functional",
                                             "skip": {"page": "gained-steps.md"}, "scaffolded": "", "entry": {}}}]

    def test_a_draft_replaces_the_skip_entry(self):
        row = {"key": self.KEY, "kind": "drafted", "fix": True,
               "scenario": {"needs": ["gateway"], "path": "gained-steps", "assert": ["agctl config dump"]}}
        M.apply_rows(self.dt, self.CANDIDATES, [row])
        data = self.data()
        self.assertEqual(data["scenarios"]["gained-steps-functional"],
                         {"type": "functional", "page": "gained-steps.md", "needs": ["gateway"],
                          "path": "gained-steps", "assert": ["agctl config dump"]})
        self.assertNotIn({"page": "gained-steps.md"}, data["skip"])
        self.assertEqual(list(data["scenarios"]), ["alpha", "gained-steps-functional", "zebra"])
        self.assertIn("# Pages with deliberately no test.", self.manifest.read_text())

    def test_a_decline_records_the_reason_on_the_skip_entry(self):
        row = {"key": self.KEY, "kind": "declined", "fix": False, "reason": "private",
               "public_reason": "Needs a live LLM provider."}
        M.apply_rows(self.dt, self.CANDIDATES, [row])
        self.assertIn({"page": "gained-steps.md", "reason": "Needs a live LLM provider."}, self.data()["skip"])
        self.assertNotIn("gained-steps-functional", self.data()["scenarios"])

    def test_a_second_attempt_starts_from_the_skip_entry_again(self):
        """The second attempt runs on the first attempt's manifest, where the
        draft took the `skip:` entry: `skip entry ... not found` failed the job."""
        drafted = {"key": self.KEY, "kind": "drafted", "fix": True,
                   "scenario": {"needs": ["gateway"], "path": "gained-steps", "assert": ["agctl config dump"]}}
        M.apply_rows(self.dt, self.CANDIDATES, [drafted])
        again = dict(drafted, scenario={"needs": ["gateway"], "path": "gained-steps", "assert": ["true"]})
        M.apply_rows(self.dt, self.CANDIDATES, [again])
        data = self.data()
        self.assertEqual(data["scenarios"]["gained-steps-functional"]["assert"], ["true"])
        self.assertNotIn({"page": "gained-steps.md"}, data["skip"])
        M.apply_rows(self.dt, self.CANDIDATES, [{"key": self.KEY, "kind": "declined", "fix": False,
                                                 "public_reason": "Needs a live LLM provider."}])
        data = self.data()
        self.assertNotIn("gained-steps-functional", data["scenarios"])
        self.assertIn({"page": "gained-steps.md", "reason": "Needs a live LLM provider."}, data["skip"])
        self.assertEqual([e["page"] for e in data["skip"]].count("gained-steps.md"), 1)

    def test_a_draft_that_did_not_pass_goes_back_to_skip_with_a_reason(self):
        row = {"key": self.KEY, "kind": "drafted", "fix": True,
               "scenario": {"needs": ["gateway"], "path": "gained-steps", "assert": ["agctl config dump"]}}
        M.apply_rows(self.dt, self.CANDIDATES, [row])
        text = M.revert_skip_draft(self.manifest.read_text(), "gained-steps-functional",
                                   {"page": "gained-steps.md"}, "A drafted test did not pass.")
        data = yaml.safe_load(text)
        self.assertNotIn("gained-steps-functional", data["scenarios"])
        self.assertIn({"page": "gained-steps.md", "reason": "A drafted test did not pass."}, data["skip"])

    def test_a_draft_that_was_never_written_still_gets_its_reason(self):
        text = M.revert_skip_draft(MANIFEST, "gained-steps-functional", {"page": "gained-steps.md"}, "Why.")
        self.assertIn({"page": "gained-steps.md", "reason": "Why."}, yaml.safe_load(text)["skip"])

    def test_the_last_skip_entry_comes_back_into_an_emptied_section(self):
        for skip in ("skip: []\n", "skip:\n", ""):
            text = M.revert_skip_draft(skip + "scenarios:\n  a:\n    page: a.md\n", "x-functional",
                                       {"page": "x.md"}, "Why.")
            self.assertEqual(yaml.safe_load(text)["skip"], [{"page": "x.md", "reason": "Why."}], skip)

    def test_a_new_reason_replaces_the_old_one(self):
        lines = M.set_skip_reason(MANIFEST.split("\n"), {"page": "needs-cloud.md"}, "Needs an EKS cluster.")
        self.assertIn({"page": "needs-cloud.md", "reason": "Needs an EKS cluster."},
                      yaml.safe_load("\n".join(lines))["skip"])

    def test_type_check_apply_takes_the_reason_with_the_skip_entry(self):
        """A skipped page with a reason that gains resources still becomes a schema test."""
        f = TC.Finding(manifest=REL, kind="skip-checkable", severity="error", ref={"page": "needs-cloud.md"},
                       message="")
        out, _ = TC.apply_fixes(MANIFEST, [f])
        data = yaml.safe_load(out)
        self.assertEqual([s["page"] for s in data["skip"]], ["about.md", "gained-steps.md"])
        self.assertEqual(data["scenarios"]["needs-cloud-schema"]["type"], "schema")


if __name__ == "__main__":
    unittest.main()
