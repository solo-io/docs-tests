#!/usr/bin/env python3
"""The schema check counts only validated resources, and checks each version tree
against that version's CRDs (solo-io/docs-tests#19).

Before: a scenario of only Gateway API kinds passed with nothing validated, and
every tree was checked against one CRD set with gates resolved as `main`.
"""
import contextlib
import importlib.util
import io
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

HUGO = """params:
  versions:
    - version: "1.8.x"
      linkVersion: "main"
    - version: "1.7.x"
      linkVersion: "latest"
"""

# `retries` exists only in the newer CRD, the way a field added on main would.
CRD = """apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
spec:
  group: example.dev
  names: {{kind: Policy}}
  versions:
  - name: v1
    served: true
    schema:
      openAPIV3Schema:
        type: object
        properties:
          apiVersion: {{type: string}}
          kind: {{type: string}}
          metadata: {{type: object}}
          spec:
            type: object
            properties:
              timeout: {{type: string}}{extra}
"""
OLD_CRD = CRD.format(extra="")
NEW_CRD = CRD.format(extra="\n              retries: {type: integer}")


def page(body):
    return f"""---
title: Policy
test:
  policy:
    type: schema
    steps:
    - path: policy
---

{body}
"""


def policy_block(spec):
    return f"""```yaml {{paths="policy"}}
kubectl apply -f- <<EOF
apiVersion: example.dev/v1
kind: Policy
metadata:
  name: p
spec:
  {spec}
EOF
```"""


ROUTE_ONLY = page("""```yaml {paths="policy"}
kubectl apply -f- <<EOF
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: r
spec: {}
EOF
```""")

# The gate shows each version the field its own release has.
GATED = page(
    '{{< version include-if="1.7.x" >}}\n' + policy_block("timeout: 10s") + "\n{{< /version >}}\n\n"
    '{{< version include-if="1.8.x" >}}\n' + policy_block("retries: 3") + "\n{{< /version >}}"
)


def quiet(fn, *args):
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return fn(*args)


class Base(unittest.TestCase):
    def setUp(self):
        self.repo = pathlib.Path(tempfile.mkdtemp())
        (self.repo / "hugo.yaml").write_text(HUGO)
        self.old = pathlib.Path(tempfile.mkdtemp())
        (self.old / "policy.yaml").write_text(OLD_CRD)
        self.new = pathlib.Path(tempfile.mkdtemp())
        (self.new / "policy.yaml").write_text(NEW_CRD)

    def write(self, version, text):
        rel = f"content/docs/kubernetes/{version}/policy.md"
        (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / rel).write_text(text)
        return f"{rel}::policy"

    def run_check(self, *crd_dirs):
        """Each argument is a --crd-dir value, or a whole --flag=value."""
        import doc_test_schema_check
        # --no-apiserver first, so a test that passes --apiserver still turns it on.
        argv = ["doc_test_schema_check.py", "--no-apiserver", "--repo-root", str(self.repo),
                "--docs-tests-root", str(self.repo), "--report-file", str(self.repo / "out/schema.yaml")]
        for d in crd_dirs:
            argv += [d] if d.startswith("--") else ["--crd-dir", d]
        with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""}):
            code = quiet(doc_test_schema_check.main)
        return code, yaml.safe_load((self.repo / "out/schema.yaml").read_text())["tests"]


@unittest.skipUnless(importlib.util.find_spec("jsonschema"), "jsonschema is not installed")
class SchemaCheckTests(Base):
    def test_scenario_with_no_crd_kind_fails(self):
        key = self.write("main", ROUTE_ONLY)
        code, tests = self.run_check(str(self.new))
        self.assertEqual(code, 1)
        self.assertIn("found only HTTPRoute", tests[key]["error"])

    def test_each_tree_uses_its_own_crds_and_gates(self):
        latest = self.write("latest", GATED)
        main = self.write("main", GATED)
        code, tests = self.run_check(f"latest={self.old}", f"main={self.new}")
        self.assertEqual(code, 0, tests)
        self.assertEqual(tests[latest]["status"], "passed")
        self.assertEqual(tests[main]["status"], "passed")

    def test_latest_page_resolves_gates_as_latest(self):
        """Resolved as main, the latest page would show `retries` and fail the 1.7 CRD."""
        latest = self.write("latest", GATED)
        code, tests = self.run_check(str(self.old))
        self.assertEqual(code, 0, tests)
        self.assertEqual(tests[latest]["status"], "passed")

    def test_main_only_field_fails_older_crds(self):
        """The check is real: main's gated field is rejected by a CRD that lacks it."""
        main = self.write("main", GATED)
        code, tests = self.run_check(str(self.old))
        self.assertEqual(code, 1)
        self.assertIn("retries", tests[main]["error"])

    def test_untagged_manifest_on_the_page_is_checked(self):
        """The badge covers every resource on the page, not only the tagged ones."""
        untagged = policy_block("bogus: 1").replace(' {paths="policy"}', "")
        key = self.write("main", page(policy_block("timeout: 10s") + "\n\n" + untagged))
        code, tests = self.run_check(str(self.new))
        self.assertIn("Policy at spec", tests[key]["error"])
        self.assertIn("bogus", tests[key]["error"])

    def test_bare_dir_is_the_fallback(self):
        latest = self.write("latest", GATED)
        main = self.write("main", GATED)
        code, tests = self.run_check(f"latest={self.old}", str(self.new))
        self.assertEqual(code, 0, tests)

    def test_frozen_tree_is_left_out_by_default(self):
        """Functional runs never test a frozen release tree, and neither does a plain schema run."""
        key = self.write("1.6.x", page(policy_block("timeout: 10s")))
        code, tests = self.run_check(str(self.old))
        self.assertNotIn(key, tests or {})

    def test_versions_checks_a_frozen_tree_against_its_own_crds(self):
        ok = self.write("1.6.x", page(policy_block("timeout: 10s")))
        code, tests = self.run_check("--versions=1.6.x", f"1.6.x={self.old}")
        self.assertEqual(code, 0, tests)
        self.assertEqual(tests[ok]["status"], "passed")
        bad = self.write("1.6.x", page(policy_block("retries: 3")))
        code, tests = self.run_check("--versions=1.6.x", f"1.6.x={self.old}")
        self.assertEqual(code, 1)
        self.assertIn("retries", tests[bad]["error"])

    def test_frozen_page_gated_empty_is_not_applicable(self):
        """Both gates name newer releases, so the 1.6.x page shows nothing: not a failure there."""
        key = self.write("1.6.x", GATED)
        code, tests = self.run_check("--versions=1.6.x", f"1.6.x={self.old}")
        self.assertEqual(code, 0, tests)
        self.assertNotIn(key, tests or {})

    def test_latest_with_nothing_to_check_fails_even_under_versions(self):
        """`--versions latest main` (the docs hub) must not exempt `latest` the way it exempts frozen trees."""
        key = self.write("latest", ROUTE_ONLY)
        code, tests = self.run_check("--versions=latest", f"latest={self.new}")
        self.assertEqual(code, 1)
        self.assertEqual(tests[key]["status"], "failed")

    def test_main_with_nothing_to_check_is_not_applicable_under_versions(self):
        key = self.write("main", ROUTE_ONLY)
        code, tests = self.run_check("--versions=main", f"main={self.new}")
        self.assertEqual(code, 0, tests)
        self.assertNotIn(key, tests or {})

    def test_apiserver_versions_per_tree(self):
        import doc_test_schema_check as sc
        self.assertEqual(sc.parse_apiserver_versions(["1.36", "2.1.x=1.31"]), {None: "1.36", "2.1.x": "1.31"})
        self.assertEqual(sc.parse_apiserver_versions([]), {})

    def test_version_with_no_crds_fails(self):
        latest = self.write("latest", GATED)
        code, tests = self.run_check(f"main={self.new}")
        self.assertEqual(code, 1)
        self.assertIn("no CRD schemas for version 'latest'", tests[latest]["error"])


ROUTE_CRD = """apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
spec:
  group: gateway.networking.k8s.io
  names: {kind: HTTPRoute}
  versions:
  - name: v1
    served: true
    schema:
      openAPIV3Schema:
        type: object
        properties:
          apiVersion: {type: string}
          kind: {type: string}
          metadata: {type: object}
          spec:
            type: object
            properties:
              hostnames: {type: array, items: {type: string}}
  - name: v1alpha1
    served: false
    schema:
      openAPIV3Schema: {type: object}
"""

CONFIG_SCHEMA = """{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "type": "object",
  "additionalProperties": false,
  "properties": {
    "binds": {"type": "array", "items": {"type": "object", "additionalProperties": false,
              "properties": {"port": {"type": "integer"}}}},
    "llm": {"type": "object"}
  }
}"""


def route(api_version, spec):
    return page(f"""```yaml {{paths="policy"}}
kubectl apply -f- <<EOF
apiVersion: {api_version}
kind: HTTPRoute
metadata:
  name: r
spec:
  {spec}
EOF
```""")


def config_page(body):
    return page(f"""```sh {{paths="policy"}}
cat <<'EOF' > config.yaml
{body}
EOF
agentgateway -f config.yaml
```""")


@unittest.skipUnless(importlib.util.find_spec("jsonschema"), "jsonschema is not installed")
class RebaseShellTests(Base):
    """A site whose pages are {{< rebase >}} shells has its blocks in another
    repo. Without --upstream-root the shell has nothing to check."""

    def setUp(self):
        super().setUp()
        self.upstream = pathlib.Path(tempfile.mkdtemp())
        up = self.upstream / "content/docs/kubernetes/main/policy.md"
        up.parent.mkdir(parents=True)
        up.write_text("---\ntitle: Policy\n---\n\n" + policy_block("bogus: 1"))
        self.key = self.write("latest", page('{{< rebase file="agw-docs/kubernetes/policy.md" >}}'))

    def test_without_upstream_the_shell_has_nothing_to_check(self):
        code, tests = self.run_check(str(self.new))
        self.assertEqual(code, 1)
        self.assertIn("found no recognizable", tests[self.key]["error"])

    def test_with_upstream_the_upstream_blocks_are_checked(self):
        code, tests = self.run_check(str(self.new), f"--upstream-root={self.upstream}",
                                     '--upstream-versions={"latest": "main"}')
        self.assertEqual(code, 1)
        self.assertIn("bogus", tests[self.key]["error"])

    def test_upstream_root_needs_a_version_map(self):
        import doc_test_schema_check
        argv = ["x", "--repo-root", str(self.repo), "--crd-dir", str(self.new),
                f"--upstream-root={self.upstream}"]
        with mock.patch.object(sys, "argv", argv):
            self.assertEqual(quiet(doc_test_schema_check.main), 1)


@unittest.skipUnless(importlib.util.find_spec("jsonschema"), "jsonschema is not installed")
class MoreKindsTests(Base):
    """Gateway API kinds, core kinds, and standalone config files."""

    def setUp(self):
        super().setUp()
        self.gw = pathlib.Path(tempfile.mkdtemp()) / "experimental-install.yaml"
        self.gw.write_text(ROUTE_CRD)
        self.config = pathlib.Path(tempfile.mkdtemp()) / "config.json"
        self.config.write_text(CONFIG_SCHEMA)

    def test_gateway_api_kind_is_checked(self):
        key = self.write("main", route("gateway.networking.k8s.io/v1", "hostnames: [a.example.com]"))
        code, tests = self.run_check(str(self.new), str(self.gw))
        self.assertEqual(code, 0, tests)
        key = self.write("main", route("gateway.networking.k8s.io/v1", "hostname: a.example.com"))
        code, tests = self.run_check(str(self.new), str(self.gw))
        self.assertIn("hostname", tests[key]["error"])

    def test_unserved_api_version_fails(self):
        key = self.write("main", route("gateway.networking.k8s.io/v1alpha1", "hostnames: [a]"))
        code, tests = self.run_check(str(self.gw))
        self.assertIn("is not served by its CRD (serves gateway.networking.k8s.io/v1)", tests[key]["error"])

    def test_unknown_kind_in_a_known_group_fails(self):
        # The tree has example.dev CRDs (Policy), so a kind it lacks in that
        # group is one kubectl rejects, such as a kind a later release added.
        key = self.write("main", page(policy_block("timeout: 10s").replace("kind: Policy", "kind: ListenerPolicy")))
        code, tests = self.run_check(str(self.new))
        self.assertEqual(code, 1)
        self.assertIn("kind ListenerPolicy does not exist in example.dev for this version (known: Policy)",
                      tests[key]["error"])

    def test_same_kind_in_another_group_is_not_matched(self):
        key = self.write("main", route("networking.istio.io/v1", "anything: 1"))
        code, tests = self.run_check(str(self.gw))
        self.assertIn("found only HTTPRoute", tests[key]["error"])

    def run_config(self, version, text, *extra):
        rel = f"content/docs/standalone/{version}/config.md"
        (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / rel).write_text(text)
        code, tests = self.run_check(str(self.new), *extra)
        return code, tests[f"{rel}::policy"]

    def test_standalone_config_file_is_checked(self):
        code, result = self.run_config("main", config_page("binds:\n- port: 3000"), f"--config-schema={self.config}")
        self.assertEqual(result["status"], "passed", result)
        # The badge names config files here, never Kubernetes resources.
        self.assertEqual(result["extra_types"], ["config"])
        code, result = self.run_config("main", config_page("binds:\n- prot: 3000"), f"--config-schema={self.config}")
        self.assertIn("config file at binds/0", result["error"])

    def test_untagged_visible_config_block_is_checked(self):
        """The reader's copy is untagged; the test runs a hidden copy of it."""
        body = config_page("binds:\n- port: 3000").replace("---\n\n```sh", "---\n\n```yaml\nbinds:\n- prot: 3000\n```\n\n```sh", 1)
        code, result = self.run_config("main", body, f"--config-schema={self.config}")
        self.assertIn("config file at binds/0", result["error"])

    def test_lookalikes_are_not_config_files(self):
        import doc_test_schema_check as S
        v = S.load_config_schema(self.config)
        v.schema["properties"]["services"] = {"type": "array"}
        v.schema["properties"]["config"] = {"type": "object"}
        self.assertTrue(S.is_config_file({"binds": [{"port": 1}]}, v))
        # Docker Compose's `services:` is a mapping; the config's is a list.
        self.assertFalse(S.is_config_file({"services": {"redis": {"image": "redis"}}}, v))
        # Helm values for the standalone chart nest the whole config.
        self.assertFalse(S.is_config_file({"config": {"binds": []}}, v))
        self.assertFalse(S.is_config_file({"binds": [{"port": 1}]}, v, "binds:\n- port: 1\n  # ...\n"))
        self.assertFalse(S.is_config_file({"binds": [{"port": 1}]}, v, "binds:\n- port: 1\n  # ... your listeners ...\n"))
        # A comment that only mentions an ellipsis later is not an elision.
        self.assertTrue(S.is_config_file({"binds": [{"port": 1}]}, v, "binds:\n- port: 1  # see ... below\n"))

    def test_shell_variable_is_not_judged(self):
        key = self.write("main", route("gateway.networking.k8s.io/v1", "hostnames: [\"${DOMAIN}\"]"))
        ROUTE = ROUTE_CRD.replace("items: {type: string}", "items: {type: string, pattern: '^[a-z.]+$'}")
        self.gw.write_text(ROUTE)
        code, tests = self.run_check(str(self.gw))
        self.assertEqual(code, 0, tests)
        self.write("main", route("gateway.networking.k8s.io/v1", "hostnames: [A_B]"))
        code, tests = self.run_check(str(self.gw))
        self.assertIn("does not match", tests[key]["error"])

    def test_angle_bracket_placeholder_is_not_judged(self):
        key = self.write("main", route("gateway.networking.k8s.io/v1", "hostnames: [\"<your-domain>\"]"))
        ROUTE = ROUTE_CRD.replace("items: {type: string}", "items: {type: string, pattern: '^[a-z.]+$'}")
        self.gw.write_text(ROUTE)
        code, tests = self.run_check(str(self.gw))
        self.assertEqual(code, 0, tests)
        # A comparison such as `a < b` is not a placeholder.
        self.write("main", route("gateway.networking.k8s.io/v1", "hostnames: [\"a < b\"]"))
        code, tests = self.run_check(str(self.gw))
        self.assertIn("does not match", tests[key]["error"])

    def test_config_schema_is_per_version(self):
        code, result = self.run_config("latest", config_page("binds:\n- port: 3000"), f"--config-schema=main={self.config}")
        self.assertIn("found no recognizable", result["error"])

    def test_fragment_and_kubernetes_pages_are_not_config_files(self):
        code, result = self.run_config("main", config_page("policies:\n  cors: {}"), f"--config-schema={self.config}")
        self.assertIn("found no recognizable", result["error"])
        key = self.write("main", config_page("binds:\n- prot: 3000"))
        code, tests = self.run_check(str(self.new), f"--config-schema={self.config}")
        self.assertIn("found no recognizable", tests[key]["error"])


KUBECONFORM = os.environ.get("KUBECONFORM") or shutil.which("kubeconform")


@unittest.skipUnless(importlib.util.find_spec("jsonschema"), "jsonschema is not installed")
@unittest.skipUnless(KUBECONFORM, "kubeconform is not installed (set KUBECONFORM to its path)")
class KubeconformTests(Base):
    """Needs kubeconform and network access to its schema registry."""

    def service(self, port):
        # `Unknown` is in a group the tree has no CRDs for, so it stays
        # unchecked. In example.dev, whose Policy CRD the tree has, it would be
        # a kind that does not exist there: a finding.
        return self.write("main", page(f"""```yaml {{paths="policy"}}
apiVersion: v1
kind: Service
metadata:
  name: s
spec:
  ports:
  - port: {port}
---
apiVersion: other.example/v1
kind: Unknown
metadata:
  name: u
```"""))

    def test_core_kind_is_checked(self):
        key = self.service(8080)
        code, tests = self.run_check(str(self.new), f"--kubeconform={KUBECONFORM}", "--kubernetes-version=1.36.0")
        self.assertEqual(code, 0, tests)
        key = self.service('"http"')
        code, tests = self.run_check(str(self.new), f"--kubeconform={KUBECONFORM}", "--kubernetes-version=1.36.0")
        self.assertIn("Service at /spec/ports/0/port", tests[key]["error"])

    def test_kind_without_api_version_is_not_kubernetes(self):
        """An agentgateway config resource for `agctl standalone apply`."""
        key = self.write("main", page("""```yaml {paths="policy"}
apiVersion: v1
kind: Service
metadata:
  name: s
spec:
  ports:
  - port: 8080
---
kind: llm.model
value:
  name: example-model
```"""))
        code, tests = self.run_check(str(self.new), f"--kubeconform={KUBECONFORM}", "--kubernetes-version=1.36.0")
        self.assertEqual(code, 0, tests)
        self.assertEqual(tests[key]["status"], "passed", tests[key])

    def test_without_kubeconform_core_kinds_are_unchecked(self):
        key = self.service(8080)
        code, tests = self.run_check(str(self.new))
        self.assertIn("found only Service, Unknown", tests[key]["error"])


class ParseVersionedTests(unittest.TestCase):
    def test_forms(self):
        import doc_test_schema_check as S
        paths = S.parse_versioned(["latest=a", "/tmp/x=y", "main=b", "c"])
        self.assertEqual(paths["latest"], [pathlib.Path("a").resolve()])
        self.assertEqual(paths[None], [pathlib.Path("/tmp/x=y").resolve(), pathlib.Path("c").resolve()])


# Gateway API 1.7's address item: a oneOf whose branches name only `type` and
# `value`, beside the item's own `routability` field.
ADDRESS_ITEM = {
    "type": "object",
    "oneOf": [
        {"properties": {"type": {"enum": ["IPAddress"]}, "value": {"anyOf": [{"format": "ipv4"}, {"format": "ipv6"}]}}},
        {"properties": {"type": {"not": {"enum": ["IPAddress"]}}}},
    ],
    "properties": {
        "type": {"type": "string"},
        "value": {"type": "string"},
        "routability": {"type": "string"},
    },
}


@unittest.skipUnless(importlib.util.find_spec("jsonschema"), "jsonschema is not installed")
class MakeStrictTests(unittest.TestCase):
    def validator(self, schema):
        import copy
        import doc_test_schema_check as S
        return S._validator(S._make_strict(copy.deepcopy(schema)))

    def test_oneof_branch_does_not_reject_a_sibling_field(self):
        v = self.validator(ADDRESS_ITEM)
        self.assertEqual([e.message for e in v.iter_errors({"type": "IPAddress", "routability": "Cluster"})], [])

    def test_unknown_field_is_still_rejected(self):
        v = self.validator(ADDRESS_ITEM)
        errors = [e.message for e in v.iter_errors({"type": "IPAddress", "bogus": "x"})]
        self.assertTrue(any("bogus" in m for m in errors), errors)

    def test_posix_class_in_pattern_reads_like_re2(self):
        # kagent's Harness image pattern. Python's `re` has no [:space:], so
        # before the rewrite any value with s, p, a, c, or e failed.
        schema = {"type": "string", "pattern": "^[^[:space:]@]+@sha256:[a-f0-9]{64}$"}
        v = self.validator(schema)
        good = "ghcr.io/kagent-dev/kagent/golang-adk@sha256:" + "a" * 64
        self.assertEqual([e.message for e in v.iter_errors(good)], [])
        self.assertTrue(list(v.iter_errors("has space@sha256:" + "a" * 64)))
        self.assertTrue(list(v.iter_errors("ghcr.io/x:latest")))

    def test_field_named_pattern_is_not_rewritten(self):
        schema = {"type": "object", "properties": {"pattern": {"type": "string", "pattern": "^[[:digit:]]+$"}}}
        v = self.validator(schema)
        self.assertEqual([e.message for e in v.iter_errors({"pattern": "123"})], [])
        self.assertTrue(list(v.iter_errors({"pattern": "abc"})))

    def test_field_named_like_a_keyword_is_still_tightened(self):
        schema = {"type": "object", "properties": {"not": {"type": "object", "properties": {"a": {"type": "string"}}}}}
        v = self.validator(schema)
        errors = [e.message for e in v.iter_errors({"not": {"a": "x", "bogus": 1}})]
        self.assertTrue(any("bogus" in m for m in errors), errors)


if __name__ == "__main__":
    unittest.main()
