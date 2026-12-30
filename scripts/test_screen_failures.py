#!/usr/bin/env python3
"""Tests for screen_failures.py and the pending cap in annotations.py.

Run: python3 -m unittest discover -s scripts -p 'test_*.py'
"""
import datetime as dt
import json
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import annotations as A  # noqa: E402
import screen_failures as s  # noqa: E402

TODAY = dt.date(2026, 12, 15)


def failure(key, output, step=True, **extra):
    return {"key": key, "page": key.split("::")[0], "test": "t", "type": "functional",
            "step": {"kind": "setup", "file": "p.md", "line": 3, "command": "kubectl apply -f x.yaml"} if step else None,
            "output": output, **extra}


class SignatureTests(unittest.TestCase):
    def sig(self, output, **kw):
        r = s.signature(failure("p.md::t", output, **kw))
        return r and r[0]

    def test_kind_create_failure_without_a_step(self):
        self.assertEqual(self.sig("Creating cluster ...\nERROR: failed to create cluster: node(s) failed", step=False),
                         "cluster never came up")

    def test_kind_create_failure_in_a_page_step_is_the_pages(self):
        self.assertIsNone(self.sig("ERROR: failed to create cluster: bad config", step=True))

    def test_image_pull_timeout(self):
        out = ('Warning Failed pod/x Failed to pull image "cr.kgateway.dev/x:v1": rpc error: failed to do request: '
               'Head "https://cr.kgateway.dev/v2/x": dial tcp 1.2.3.4:443: i/o timeout')
        self.assertEqual(self.sig("timed out waiting", image_pull_errors=out), "image pull timeout or rate limit")

    def test_image_pull_not_found_is_not_screened(self):
        out = 'Failed to pull image "cr.kgateway.dev/x:v9": rpc error: manifest unknown: not found'
        self.assertIsNone(self.sig("ErrImagePull", image_pull_errors=out))

    def test_docker_hub_rate_limit(self):
        self.assertEqual(self.sig("toomanyrequests: You have reached your unauthenticated pull rate limit."),
                         "registry rate limit")

    def test_product_429_is_not_screened(self):
        # A rate limit guide's own check sees a 429 from the gateway.
        self.assertIsNone(self.sig("< HTTP/1.1 429 Too Many Requests\nexpected 200"))

    def test_missing_credential(self):
        self.assertEqual(self.sig("line 4: OPENAI_API_KEY: unbound variable"), "missing credential")

    def test_other_unbound_variable_is_not_screened(self):
        self.assertIsNone(self.sig("line 4: GATEWAY_IP: unbound variable"))

    def test_api_server_refused(self):
        self.assertEqual(self.sig("The connection to the server 127.0.0.1:41235 was refused - did you specify "
                                  "the right host or port?"), "API server unreachable")

    def test_localhost_gateway_refused_is_not_screened(self):
        self.assertIsNone(self.sig("curl: (7) Failed to connect to localhost port 3000: Connection refused"))

    def test_schema_failures_are_never_screened(self):
        f = failure("p.md::t::schema", "toomanyrequests: You have reached your pull rate limit", type="schema")
        self.assertIsNone(s.signature(f))


class UnreleasedTests(unittest.TestCase):
    """Rule 0: a `latest` schema failure for a field only `main` (the unreleased schema) has."""

    LATEST = "content/en/agw/standalone/latest/llm/models.md::models-schema"
    MAIN = "content/en/agw/standalone/main/llm/models.md::models-schema"
    UNKNOWN = ("content/en/agw/standalone/latest/llm/models.md:27: config file at llm/models/0: "
               "Additional properties are not allowed ('metadata' was unexpected)")

    def schema_failure(self, output=UNKNOWN, key=LATEST):
        return failure(key, output, step=False, type="schema")

    def test_screened_when_the_main_twin_passed(self):
        res = s.screen([self.schema_failure()], {}, TODAY, 3, passed={self.MAIN})
        self.assertEqual(res["to_model"], [])
        row = res["prescreened"][0]["row"]
        self.assertEqual(row["kind"], s.UNRELEASED_KIND)
        self.assertFalse(row["fix"])
        self.assertIn("'metadata'", row["reason"])

    def test_row_survives_merge(self):
        res = s.screen([self.schema_failure()], {}, TODAY, 3, passed={self.MAIN})
        summary, failures = s.merge({"prescreened": res["prescreened"]}, {"failures": []}, [])
        self.assertEqual([r["kind"] for r in summary["failures"]], [s.UNRELEASED_KIND])
        self.assertEqual(len(failures), 1)

    def test_not_screened_when_the_main_twin_did_not_pass(self):
        res = s.screen([self.schema_failure()], {}, TODAY, 3, passed=set())
        self.assertEqual(len(res["to_model"]), 1)

    def test_not_screened_without_results(self):
        res = s.screen([self.schema_failure()], {}, TODAY, 3)
        self.assertEqual(len(res["to_model"]), 1)

    def test_a_type_error_is_not_screened(self):
        out = "x.md:3: config file at llm/models/0/name: 5 is not of type 'string'"
        res = s.screen([self.schema_failure(out)], {}, TODAY, 3, passed={self.MAIN})
        self.assertEqual(len(res["to_model"]), 1)

    def test_one_other_error_line_keeps_it_for_the_model(self):
        out = self.UNKNOWN + "\nx.md:9: kind Foo does not exist in agentgateway.dev for this version"
        res = s.screen([self.schema_failure(out)], {}, TODAY, 3, passed={self.MAIN})
        self.assertEqual(len(res["to_model"]), 1)

    def test_a_main_page_is_never_screened(self):
        res = s.screen([self.schema_failure(key=self.MAIN)], {}, TODAY, 3, passed={self.MAIN})
        self.assertEqual(len(res["to_model"]), 1)

    def test_a_functional_failure_is_never_screened(self):
        f = failure(self.LATEST, self.UNKNOWN)
        res = s.screen([f], {}, TODAY, 3, passed={self.MAIN})
        self.assertEqual(len(res["to_model"]), 1)

    def test_passed_keys_reads_the_merged_report(self):
        report = {"tests": {self.MAIN: {"status": "passed"}, self.LATEST: {"status": "failed"}}}
        self.assertEqual(s.passed_keys(report), {self.MAIN})


class FingerprintTests(unittest.TestCase):
    def test_noise_does_not_change_the_hash(self):
        a = failure("k::t", "2026-12-14T03:01:02Z pod/agw-7d9f8c6b5d-x2k9p not ready after 120s at 10.244.0.5:8080")
        b = failure("k::t", "2026-12-15T04:11:22.123Z pod/agw-5c4b7f9d8b-qw7zt not ready after 95s at 10.244.1.7:8080")
        self.assertEqual(s.fingerprint(a), s.fingerprint(b))

    def test_a_different_error_changes_the_hash(self):
        a = failure("k::t", "error: field spec.foo not found")
        b = failure("k::t", "error: field spec.bar not found")
        self.assertNotEqual(s.fingerprint(a), s.fingerprint(b))

    def test_line_moves_do_not_change_the_hash(self):
        a, b = failure("k::t", "boom"), failure("k::t", "boom")
        b["step"]["line"] = 99
        self.assertEqual(s.fingerprint(a), s.fingerprint(b))


class ScreenTests(unittest.TestCase):
    def test_cap_is_stable_and_after_screening(self):
        fs = [failure(f"p{i}.md::t", "real error") for i in (5, 1, 4, 2, 3)]
        fs.append(failure("p0.md::t", "toomanyrequests: You have reached your pull rate limit"))
        res = s.screen(fs, {}, TODAY, 3)
        self.assertEqual([f["key"] for f in res["to_model"]], ["p1.md::t", "p2.md::t", "p3.md::t"])
        self.assertEqual([f["key"] for f in res["deferred"]], ["p4.md::t", "p5.md::t"])
        self.assertEqual([p["row"]["key"] for p in res["prescreened"]], ["p0.md::t"])
        self.assertEqual(res["prescreened"][0]["row"]["screened"], "pattern")

    def test_memory_skips_an_unchanged_failure(self):
        f = failure("p.md::t", "product returns 500")
        mem = {"p.md::t": {"hash": s.fingerprint(f), "kind": "product", "date": "2026-12-10", "reason": "bug"}}
        res = s.screen([f], mem, TODAY, 3)
        self.assertEqual(res["to_model"], [])
        row = res["prescreened"][0]["row"]
        self.assertEqual((row["kind"], row["screened"], row["since"]), ("product", "memory", "2026-12-10"))
        self.assertIn("Unchanged since 2026-12-10, verdict product", row["reason"])

    def test_memory_expires_after_seven_days(self):
        f = failure("p.md::t", "product returns 500")
        mem = {"p.md::t": {"hash": s.fingerprint(f), "kind": "product", "date": "2026-12-08"}}
        self.assertEqual(len(s.screen([f], mem, TODAY, 3)["to_model"]), 1)

    def test_memory_ignored_when_the_output_changed(self):
        f = failure("p.md::t", "a new error")
        mem = {"p.md::t": {"hash": "nope", "kind": "unknown", "date": "2026-12-14"}}
        self.assertEqual(len(s.screen([f], mem, TODAY, 3)["to_model"]), 1)

    def run_day(self, fs, memory, today, verdict="content"):
        """One daily run: screen, then remember every row with the same verdict. Returns (sent keys, new memory)."""
        res = s.screen(fs, memory, today, 3)
        state = {"prescreened": res["prescreened"], "hashes": res["hashes"],
                 "to_model": [f["key"] for f in res["to_model"]]}
        # A `content` or `test` row carries a fix here (one that did not help, so the failure is back
        # the next day): with no fix it would be remembered for NO_FIX_MEMORY_DAYS days.
        fixed = verdict in s.NO_FIX_KINDS
        summary = {"failures": [{"key": f["key"], "kind": verdict, "fix": fixed, "files": ["x"] if fixed else []}
                                for f in res["to_model"]]}
        return state["to_model"], s.remember(state, summary, memory, today)

    def test_the_cap_rotates_so_unfixable_failures_do_not_hold_the_places(self):
        fs = [failure(f"{k}.md::t", "real error") for k in "fedcba"]
        day1, memory = self.run_day(fs, {}, TODAY)
        self.assertEqual(day1, ["a.md::t", "b.md::t", "c.md::t"])
        # A `content` fix is never remembered as a verdict, but the date it was sent is.
        self.assertEqual(sorted(memory), [s.ATTEMPTS_KEY])
        day2, memory = self.run_day(fs, memory, TODAY + dt.timedelta(days=1))
        self.assertEqual(day2, ["d.md::t", "e.md::t", "f.md::t"])
        day3, memory = self.run_day(fs, memory, TODAY + dt.timedelta(days=2))
        self.assertEqual(day3, ["a.md::t", "b.md::t", "c.md::t"])
        # A failure never sent goes ahead of every one that was.
        fs.append(failure("z.md::t", "real error"))
        day4, _ = self.run_day(fs, memory, TODAY + dt.timedelta(days=3))
        self.assertEqual(day4, ["z.md::t", "d.md::t", "e.md::t"])

    def test_rotation_does_not_change_the_seven_day_skip(self):
        fs = [failure(f"{k}.md::t", "real error") for k in "abcd"]
        _, memory = self.run_day(fs, {}, TODAY, verdict="product")
        res = s.screen(fs, memory, TODAY + dt.timedelta(days=1), 3)
        self.assertEqual([f["key"] for f in res["to_model"]], ["d.md::t"])
        self.assertEqual(sorted(p["row"]["key"] for p in res["prescreened"]), ["a.md::t", "b.md::t", "c.md::t"])

    def test_a_memory_that_cannot_be_read_means_key_order(self):
        fs = [failure(f"{k}.md::t", "real error") for k in "dcba"]
        for bad in ({s.ATTEMPTS_KEY: "nonsense"}, {s.ATTEMPTS_KEY: {"a.md::t": 7, "b.md::t": "not a date"}},
                    {s.ATTEMPTS_KEY: {"a.md::t": "2099-01-01"}}, {"a.md::t": "not an entry"}, [], None):
            res = s.screen(fs, bad if isinstance(bad, dict) else {}, TODAY, 3)
            self.assertEqual([f["key"] for f in res["to_model"]], ["a.md::t", "b.md::t", "c.md::t"], bad)
            self.assertEqual(s.rotate(fs, bad, TODAY)[0]["key"], "a.md::t", bad)
        self.assertEqual(s.remember({"to_model": ["a"]}, {}, {s.ATTEMPTS_KEY: [1], "x": "bad"}, TODAY),
                         {s.ATTEMPTS_KEY: {"a": "2026-12-15"}})

    def test_remember_with_no_summary_records_only_the_dates(self):
        old = {"p.md::t": {"hash": "h", "kind": "product", "date": "2026-12-14"},
               s.ATTEMPTS_KEY: {"old.md::t": "2026-01-01", "p.md::t": "2026-12-14"}}
        out = s.remember({"hashes": {"q.md::t": "h2"}, "to_model": ["q.md::t"]}, {}, old, TODAY)
        self.assertEqual(out["p.md::t"], old["p.md::t"])
        self.assertEqual(out[s.ATTEMPTS_KEY], {"p.md::t": "2026-12-14", "q.md::t": "2026-12-15"})



class MergeAndRememberTests(unittest.TestCase):
    def test_merge_adds_rows_and_failures_once(self):
        f = failure("p0.md::t", "toomanyrequests: You have reached your pull rate limit")
        state = s.screen([f], {}, TODAY, 3)
        summary, failures = s.merge(state, {"failures": []}, [])
        summary, failures = s.merge(state, summary, failures)
        self.assertEqual([r["key"] for r in summary["failures"]], ["p0.md::t"])
        self.assertEqual([x["key"] for x in failures], ["p0.md::t"])

    def test_merge_refuses_a_row_that_carries_a_fix(self):
        state = {"prescreened": [{"failure": {"key": "k"}, "row": {"key": "k", "kind": "content", "fix": True,
                                                                   "files": ["x"]}}]}
        summary, failures = s.merge(state, {}, [])
        self.assertEqual(summary["failures"], [])
        self.assertEqual(failures, [])

    def test_remember_keeps_only_non_fixable_model_verdicts(self):
        state = {"hashes": {"a": "h1", "b": "h2", "c": "h3", "d": "h4"}}
        summary = {"failures": [
            {"key": "a", "kind": "product", "fix": False, "reason": "bug"},
            {"key": "b", "kind": "content", "fix": True, "files": ["x"]},
            {"key": "c", "kind": "environment", "fix": False, "screened": "pattern"},
            {"key": "d", "kind": "unknown", "fix": False, "screened": "memory"},
        ]}
        old = {"b": {"hash": "h2", "kind": "unknown", "date": "2026-12-14"},
               "d": {"hash": "h4", "kind": "unknown", "date": "2026-12-12"},
               "z": {"hash": "x", "kind": "product", "date": "2026-11-01"}}
        out = s.remember(state, summary, old, TODAY)
        self.assertEqual(sorted(out), ["a", "d"])
        self.assertEqual(out["a"], {"hash": "h1", "kind": "product", "date": "2026-12-15", "reason": "bug"})
        self.assertEqual(out["d"]["date"], "2026-12-12")

    def test_remember_keeps_a_no_fix_verdict_with_its_surface(self):
        state = {"hashes": {"a": "h1", "b": "h2", "c": "h3", "d": "h4"}, "surfaces": {"a": "s1", "b": "s2", "c": "s3"}}
        summary = {"failures": [
            {"key": "a", "kind": "content", "fix": False, "files": [], "reason": "already fixed by the open fixer"},
            {"key": "b", "kind": "test", "fix": False},
            {"key": "c", "kind": "content", "fix": True, "files": ["x"]},
            {"key": "d", "kind": "content", "fix": False},  # no surface: nothing could tell when a fix landed
        ]}
        out = s.remember(state, summary, {}, TODAY)
        self.assertEqual(sorted(out), ["a", "b"])
        self.assertEqual(out["a"], {"hash": "h1", "kind": "content", "date": "2026-12-15",
                                    "reason": "already fixed by the open fixer", "no_fix": True, "surface": "s1"})

    def test_a_content_verdict_without_the_no_fix_tag_is_not_screened(self):
        f = failure("p.md::t", "boom")
        mem = {"p.md::t": {"hash": s.fingerprint(f), "kind": "content", "date": "2026-12-14"}}
        self.assertEqual(len(s.screen([f], mem, TODAY, 3)["to_model"]), 1)

    def test_a_no_fix_verdict_is_not_screened_without_a_surface(self):
        f = failure("p.md::t", "boom")
        mem = {"p.md::t": {"hash": s.fingerprint(f), "kind": "content", "date": "2026-12-14",
                           "no_fix": True, "surface": "s1"}}
        self.assertEqual(len(s.screen([f], mem, TODAY, 3)["to_model"]), 1)


class FixSurfaceTests(unittest.TestCase):
    """A no-fix verdict holds while the files a fix would edit are unchanged, and for MEMORY_DAYS at most."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self.tmp.name)
        self.content, self.upstream, self.dt = root / "hub", root / "consumer", root / "docs-tests"
        self.files = {
            self.content / "content/en/x/page.md": 'Intro\n{{< reuse "agw-docs/pages/snip.md" >}}\n',
            self.upstream / "assets/agw-docs/pages/snip.md": "kubectl apply -f image.yaml\n",
            self.upstream / "assets/agw-docs/pages/setup.md": "setup steps\n",
            self.upstream / "assets/agw-docs/pages/other.md": "unrelated\n",
            self.dt / "products/p/annotations/assets/agw-docs/pages/snip.md.yaml": "tests:\n- name: my-test\n",
            self.dt / "products/p/annotations/assets/agw-docs/pages/other.md.yaml": "tests:\n- name: my-test-schema\n",
            self.dt / "products/p/kubernetes/tests.yaml": (
                "scenarios:\n  my-test:\n    before:\n    - source: agw-docs/pages/setup.md\n"
                "    source: agw-docs/pages/snip.md\n  my-test-schema:\n    source: agw-docs/pages/other.md\n"),
        }
        for path, text in self.files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.f = {"key": "content/en/x/page.md::my-test::functional", "page": "content/en/x/page.md",
                  "test": "my-test", "type": "functional", "step": {"kind": "assert", "file": "content/en/x/page.md"},
                  "output": "403 pulling the image"}

    def tearDown(self):
        self.tmp.cleanup()

    def surface(self):
        return s.Surface([str(self.content), str(self.upstream)], str(self.dt))

    def day(self, memory, today):
        """Screen, and if the model ran, answer `content` with no fix. Returns (sent to the model, new memory)."""
        res = s.screen([self.f], memory, today, 3, self.surface())
        state = {"prescreened": res["prescreened"], "hashes": res["hashes"], "surfaces": res["surfaces"],
                 "to_model": [f["key"] for f in res["to_model"]]}
        summary = {"failures": [{"key": k, "kind": "content", "fix": False, "files": [],
                                 "reason": "already fixed"} for k in state["to_model"]]}
        return bool(state["to_model"]), s.remember(state, summary, memory, today)

    def edit(self, path, text):
        path.write_text(text)

    def test_unchanged_surface_skips_the_model_until_the_backstop(self):
        sent, memory = self.day({}, TODAY)
        self.assertTrue(sent)
        for n in range(1, s.MEMORY_DAYS):
            sent, memory = self.day(memory, TODAY + dt.timedelta(days=n))
            self.assertFalse(sent, f"day {n}")
        sent, _ = self.day(memory, TODAY + dt.timedelta(days=s.MEMORY_DAYS))
        self.assertTrue(sent)

    def test_the_screened_row_says_why(self):
        _, memory = self.day({}, TODAY)
        res = s.screen([self.f], memory, TODAY + dt.timedelta(days=1), 3, self.surface())
        row = res["prescreened"][0]["row"]
        self.assertEqual((row["kind"], row["fix"], row["no_fix"], row["screened"]), ("content", False, True, "memory"))
        self.assertIn("content with no fix", row["reason"])

    def test_a_change_to_any_file_a_fix_would_edit_sends_it_back(self):
        tomorrow = TODAY + dt.timedelta(days=1)
        for path in [self.content / "content/en/x/page.md",                           # the page
                     self.upstream / "assets/agw-docs/pages/snip.md",                  # a snippet it reuses
                     self.upstream / "assets/agw-docs/pages/setup.md",                 # a `before:` source
                     self.dt / "products/p/annotations/assets/agw-docs/pages/snip.md.yaml",  # its annotation
                     self.dt / "products/p/kubernetes/tests.yaml"]:                    # its manifest entry
            with self.subTest(path=path.name):
                _, memory = self.day({}, TODAY)
                original = path.read_text()
                if path.name == "tests.yaml":
                    self.edit(path, original.replace("    source: agw-docs/pages/snip.md\n",
                                                     "    source: agw-docs/pages/snip.md\n    timeout: 600\n"))
                else:
                    self.edit(path, original + "fixed\n")
                sent, _ = self.day(memory, tomorrow)
                self.edit(path, original)
                self.assertTrue(sent)

    def test_a_change_elsewhere_does_not(self):
        _, memory = self.day({}, TODAY)
        # A sibling scenario whose name starts with this one's, and its own page and annotation.
        self.edit(self.upstream / "assets/agw-docs/pages/other.md", "changed\n")
        self.edit(self.dt / "products/p/annotations/assets/agw-docs/pages/other.md.yaml",
                  "tests:\n- name: my-test-schema\n  timeout: 9\n")
        tests = self.dt / "products/p/kubernetes/tests.yaml"
        self.edit(tests, tests.read_text() + "  unrelated:\n    source: agw-docs/pages/other.md\n")
        sent, _ = self.day(memory, TODAY + dt.timedelta(days=1))
        self.assertFalse(sent)

    def test_a_changed_output_sends_it_back_even_with_the_same_surface(self):
        _, memory = self.day({}, TODAY)
        self.f["output"] = "a different error"
        sent, _ = self.day(memory, TODAY + dt.timedelta(days=1))
        self.assertTrue(sent)

    def test_a_file_that_appears_sends_it_back(self):
        _, memory = self.day({}, TODAY)
        p = self.content / "assets/agw-docs/pages/snip.md"  # the page's own repo now has the snippet
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("new copy\n")
        sent, _ = self.day(memory, TODAY + dt.timedelta(days=1))
        self.assertTrue(sent)


class MoreMergeAndRememberTests(unittest.TestCase):
    def test_merge_takes_a_no_fix_row_but_not_one_that_lost_its_tag(self):
        ok = {"failure": {"key": "a"}, "row": {"key": "a", "kind": "content", "fix": False, "files": [],
                                               "screened": "memory", "no_fix": True}}
        bad = {"failure": {"key": "b"}, "row": {"key": "b", "kind": "content", "fix": False, "files": [],
                                                "screened": "memory"}}
        summary, failures = s.merge({"prescreened": [ok, bad]}, {}, [])
        self.assertEqual([r["key"] for r in summary["failures"]], ["a"])
        self.assertEqual(failures, [{"key": "a"}])

    def test_cli_round_trip_with_missing_memory(self):
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            (d / "c.json").write_text(json.dumps([failure("p.md::t", "boom")]))
            s.main(["screen", "--failures", str(d / "c.json"), "--memory", str(d / "none.json"),
                    "--today", "2026-12-15", "--max", "3", "--out", str(d / "f.json"),
                    "--state", str(d / "st.json"), "--deferred", str(d / "def.json")])
            (d / "sum.json").write_text(json.dumps({"failures": [{"key": "p.md::t", "kind": "unknown",
                                                                  "fix": False, "reason": "?"}]}))
            s.main(["remember", "--state", str(d / "st.json"), "--summary", str(d / "sum.json"),
                    "--memory", str(d / "none.json"), "--today", "2026-12-15", "--out", str(d / "m.json")])
            mem = json.loads((d / "m.json").read_text())
            res = s.screen(json.loads((d / "c.json").read_text()), mem, TODAY, 3)
            self.assertEqual(res["to_model"], [])


class PendingCapTests(unittest.TestCase):
    def test_pending_max_takes_whole_pages_in_order(self):
        rows = [{"page": p, "kind": "tag", "label": l, "annotation": f"{p}.yaml"}
                for p, l in [("b.md", "1"), ("a.md", "1"), ("c.md", "1"), ("a.md", "2"), ("d.md", "1")]]
        orig = A.pending
        A.pending = lambda _d: rows
        try:
            with tempfile.TemporaryDirectory() as d:
                args = type("Args", (), {"annotations": d, "json": f"{d}/p.json", "max": 3,
                                         "deferred": f"{d}/def.json"})()
                A.cmd_pending(args)
                kept = json.loads(pathlib.Path(f"{d}/p.json").read_text())
                deferred = json.loads(pathlib.Path(f"{d}/def.json").read_text())
        finally:
            A.pending = orig
        self.assertEqual(sorted({r["page"] for r in kept}), ["a.md", "b.md", "c.md"])
        self.assertEqual(len([r for r in kept if r["page"] == "a.md"]), 2)
        self.assertEqual([r["page"] for r in deferred], ["d.md"])

    def pages_for(self, today, pages="abcdefg"):
        rows = [{"page": f"{p}.md", "kind": "tag", "label": "1", "annotation": f"{p}.yaml"} for p in pages]
        orig = A.pending
        A.pending = lambda _d: rows
        try:
            with tempfile.TemporaryDirectory() as d:
                args = type("Args", (), {"annotations": d, "json": f"{d}/p.json", "max": 3,
                                         "deferred": f"{d}/def.json", "today": today})()
                A.cmd_pending(args)
                kept = json.loads(pathlib.Path(f"{d}/p.json").read_text())
                deferred = json.loads(pathlib.Path(f"{d}/def.json").read_text())
        finally:
            A.pending = orig
        self.assertEqual(len(kept) + len(deferred), len(rows))
        return [r["page"] for r in kept]

    def test_pending_max_with_a_date_gives_every_page_a_turn(self):
        seen, first = set(), None
        for n in range(7):
            kept = self.pages_for((TODAY + dt.timedelta(days=n)).isoformat())
            self.assertEqual(len(kept), 3)
            if n == 1:
                self.assertFalse(set(kept) & set(first))  # the next day takes the next pages
            first = first or kept
            seen |= set(kept)
            if n == 2:
                self.assertEqual(len(seen), 7)  # 7 pages, 3 a day: all within 3 days
        # Three pages or fewer, or a date that cannot be read: sorted order.
        self.assertEqual(self.pages_for(TODAY.isoformat(), "cba"), ["c.md", "b.md", "a.md"])
        self.assertEqual(sorted(self.pages_for("someday")), ["a.md", "b.md", "c.md"])
        self.assertEqual(sorted(self.pages_for(None)), ["a.md", "b.md", "c.md"])


if __name__ == "__main__":
    unittest.main()
