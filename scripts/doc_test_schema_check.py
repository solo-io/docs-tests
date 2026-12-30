#!/usr/bin/env python3
"""'schema'-type doc test: statically validate the configuration a doc page shows
a reader against the real schema it has to satisfy.

Unlike the 'functional' type, this never stands up a cluster
or executes anything (with --apiserver it runs a local API server, but no
nodes, and nothing a page shows is stored). It catches renamed/removed/mistyped fields for near-zero
cost, and runs on every PR regardless of vendor credentials or live infrastructure.

What gets checked, and against what:

- Custom resources (agentgateway's own, and Gateway API kinds such as HTTPRoute
  or Gateway): the CRD's `spec.versions[].schema.openAPIV3Schema` for the
  manifest's `apiVersion`, from every CRD manifest passed with --crd-dir.
- Core Kubernetes kinds (Service, Deployment, Secret, ...): the Kubernetes
  OpenAPI schema, through kubeconform, when --kubeconform is given.
- Standalone config files (`binds:`, `routes:`, `llm:`, ...) on standalone
  pages: agentgateway's `schema/config.json`, when --config-schema is given.
- Helm values set on a product chart (`--set`, `-f values.yaml`), when
  --helm-chart is given: against a schema built from that chart's values.yaml
  and templates (see doc_test_helm_values.py). A value the chart doesn't have,
  or one of another type than its default, fails the scenario. Helm values don't count toward a pass, though: the
  Verified badge promises only resources and config files.

- CRD CEL rules (`x-kubernetes-validations`), which `jsonschema` ignores, when
  --apiserver is given: each custom resource that passes its CRD schema is
  also created as a dry run on a bare Kubernetes API server with the same
  CRDs installed, one server per version tree (see doc_test_apiserver.py).

Blocks that don't parse as YAML are skipped, not flagged. They don't count
toward a pass, though: a scenario in which nothing was validated fails, rather
than passing with nothing checked.

Each version tree should be checked against the release it documents, not the
default branch. Pass `--crd-dir latest=DIR --crd-dir main=DIR` (and the same for
--config-schema); see --help.
"""

import argparse
import contextlib
import io
import json
import logging
import multiprocessing
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    import yaml  # type: ignore[import-not-found]
except ModuleNotFoundError:
    yaml = None

try:
    import jsonschema  # type: ignore[import-not-found]
except ModuleNotFoundError:
    jsonschema = None

from doc_test_apiserver import ApiServer, ApiServerClient, ensure_binaries, load_crds
from doc_test_extract import Extractor, resolve_docs_tests_root
from doc_test_helm_values import HelmChart, check_blocks as check_helm_blocks, load_chart, load_overlay
from doc_test_run import (
    DEFAULT_OPTIONS,
    _mode_segment,
    build_test_cases,
    infer_version_from_sources,
    load_annotation_reports,
    parse_front_matter,
    unattached_for,
    write_job_summary,
    write_report,
)

logger = logging.getLogger(__name__)

# `kubectl apply -f- <<EOF ... EOF` (optionally `<<'EOF'` / `<<-EOF`) is the
# standard wrapper these docs use so the same block is both valid YAML to read
# and a pasteable terminal command. Standalone pages write their config the same
# way, with a redirect after the delimiter: `cat <<'EOF' > config.yaml` or
# `cat > config.yaml << 'EOF'`. Other test types run it as-is; here we only want
# the YAML in between, from every heredoc in the block.
HEREDOC_RE = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?[^\n]*\n(.*?)^\s*\1\s*$", re.DOTALL | re.MULTILINE)

# (API group, kind) -> {API version: validator}. The group keeps Gateway API's
# Gateway apart from Istio's.
CrdValidators = Dict[Tuple[str, str], Dict[str, Any]]


@dataclass
class Schemas:
    """Everything one version tree is validated against."""
    crds: CrdValidators = field(default_factory=dict)
    config: Optional[Any] = None   # validator for the standalone config file
    helm: Dict[str, HelmChart] = field(default_factory=dict)   # chart name -> values schema
    apiserver: Optional[ApiServerClient] = None   # for CEL rules, with --apiserver


def extract_yaml_documents(block_content: str) -> List[str]:
    heredocs = [m.group(2) for m in HEREDOC_RE.finditer(block_content)]
    text = "\n---\n".join(heredocs) if heredocs else block_content
    return [d for d in text.split("\n---\n") if d.strip()]


def _make_strict(node):
    """Recursively force `additionalProperties: false` onto every structured object
    in a CRD schema.

    Kubernetes CRD schemas leave `additionalProperties` unset by default, which
    means the API server *prunes* unknown fields at apply time rather than
    rejecting them -- and plain `jsonschema.validate()` treats unset the same way
    (permissive). Left alone, a renamed or misspelled field in a doc's example
    would silently validate, which defeats the entire point of the 'schema' type.
    This mirrors what `kubectl apply --validate=strict` enforces server-side.

    Only object nodes that declare `properties` are tightened; a node whose
    `additionalProperties` is already an explicit schema (the map-type pattern,
    e.g. `additionalProperties: {type: string}` for a `map[string]string`) or
    that opts out via `x-kubernetes-preserve-unknown-fields: true` is left as-is.

    Nothing under `oneOf`, `anyOf`, `allOf`, or `not` is tightened. In a
    Kubernetes structural schema those branches only constrain values: their
    `properties` name some of the object's fields, never all of them, and the
    fields an object may have come from its own `properties`, which is
    tightened. Gateway API 1.7 has `addresses[]: {oneOf: [{properties: {type,
    value}}, ...]}` beside a `routability` field. A strict branch there rejects
    every `type: IPAddress` address that sets `routability`, a valid Gateway
    (agentgateway/website run 46587542115, customize-examples.md).
    """
    if isinstance(node, dict):
        if "properties" in node and "additionalProperties" not in node and not node.get("x-kubernetes-preserve-unknown-fields"):
            node["additionalProperties"] = False
        for key, value in node.items():
            if key == "properties" and isinstance(value, dict):
                # Field name -> schema. A field may be named `not` or `allOf`.
                for field_schema in value.values():
                    _make_strict(field_schema)
            elif key not in _VALUE_VALIDATION_KEYS:
                _make_strict(value)
    elif isinstance(node, list):
        for item in node:
            _make_strict(item)
    return node


_VALUE_VALIDATION_KEYS = ("oneOf", "anyOf", "allOf", "not")


# POSIX bracket classes that the API server's Go (RE2) regex engine understands
# inside a bracket expression and Python's `re` does not. Python reads
# `[^[:space:]@]` as "none of `[:space`" followed by a literal `@]`, so a valid
# image such as `ghcr.io/x@sha256:<64 hex>` failed for containing `s` or `c`
# (kagent's Harness, SandboxTemplate, and AgentTemplate CRDs).
_POSIX_CLASSES = {
    "[:alnum:]": "0-9A-Za-z",
    "[:alpha:]": "A-Za-z",
    "[:ascii:]": "\\x00-\\x7F",
    "[:blank:]": "\\t ",
    "[:cntrl:]": "\\x00-\\x1F\\x7F",
    "[:digit:]": "0-9",
    "[:graph:]": "!-~",
    "[:lower:]": "a-z",
    "[:print:]": " -~",
    "[:punct:]": "!-/:-@\\[-`{-~",
    "[:space:]": "\\t\\n\\v\\f\\r ",
    "[:upper:]": "A-Z",
    "[:word:]": "0-9A-Za-z_",
    "[:xdigit:]": "0-9A-Fa-f",
}


def _python_patterns(node):
    """Rewrite RE2 POSIX classes in every `pattern` to what Python's `re` reads
    the same way. A field NAMED `pattern` holds a schema (a dict), not a string,
    so only string values are touched."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "pattern" and isinstance(value, str) and "[:" in value:
                for posix, python in _POSIX_CLASSES.items():
                    value = value.replace(posix, python)
                node[key] = value
            else:
                _python_patterns(value)
    elif isinstance(node, list):
        for item in node:
            _python_patterns(item)
    return node


def _validator(schema: dict):
    """A reusable validator. Building one per manifest re-checks the schema every time."""
    if jsonschema is None:
        raise RuntimeError("jsonschema is required. Install it with: pip install jsonschema")
    schema = _python_patterns(schema)
    return jsonschema.validators.validator_for(schema)(schema)


def load_crd_schemas(path: Path) -> CrdValidators:
    """Map (group, kind) -> {served version: validator}, from every CRD manifest
    in `path` (a directory of *.yaml files, or one file, such as Gateway API's
    experimental-install.yaml)."""
    if yaml is None:
        raise RuntimeError("PyYAML is required. Install it with: pip install pyyaml")

    schemas: CrdValidators = {}
    files = [path] if path.is_file() else sorted(path.glob("*.yaml"))
    for crd_file in files:
        try:
            docs = list(yaml.safe_load_all(crd_file.read_text(encoding="utf-8")))
        except yaml.YAMLError as exc:
            logger.warning("Skipping unparsable CRD file %s: %s", crd_file, exc)
            continue
        for doc in docs:
            if not isinstance(doc, dict) or doc.get("kind") != "CustomResourceDefinition":
                continue
            spec = doc.get("spec", {})
            kind = spec.get("names", {}).get("kind")
            group = spec.get("group", "")
            if not kind:
                continue
            for v in spec.get("versions", []):
                schema = v.get("schema", {}).get("openAPIV3Schema")
                if v.get("served") and schema:
                    schemas.setdefault((group, kind), {})[v["name"]] = _validator(_make_strict(schema))
    return schemas


def load_config_schema(path: Path):
    """The standalone config file's JSON schema (agentgateway's schema/config.json).

    Used as published, not made strict: unlike a CRD's, this schema already says
    where unknown fields are rejected.
    """
    return _validator(json.loads(path.read_text(encoding="utf-8")))


# `$VAR` / `${VAR}`. In an unquoted heredoc the shell fills these in before the
# resource reaches the API server, so `hostname: ${AUTH0_DOMAIN}` is a real
# hostname by then. Its pattern, format, or type can't be judged from the page.
# The same goes for a `<placeholder>` that the reader replaces, such as
# `memory: <memory-request>`. Same pattern as doc_test_apiserver.PLACEHOLDER_RE.
SHELL_VAR_RE = re.compile(r"\$\{?[A-Za-z_][A-Za-z0-9_]*|<[A-Za-z_][^<>]*>")


def _is_placeholder(value: Any) -> bool:
    return isinstance(value, str) and bool(SHELL_VAR_RE.search(value))


def _value_at(doc: Any, path: List[Any]) -> Any:
    for part in path:
        try:
            doc = doc[int(part)] if isinstance(doc, list) else doc[part]
        except (KeyError, IndexError, ValueError, TypeError):
            return None
    return doc


def _first_error(validator, instance) -> Optional[str]:
    errors = [e for e in validator.iter_errors(instance) if not _is_placeholder(e.instance)]
    err = jsonschema.exceptions.best_match(errors)
    if err is None:
        return None
    loc = "/".join(str(p) for p in err.absolute_path) or "(root)"
    return f"at {loc}: {err.message}"


def check_manifest(manifest: dict, crds: CrdValidators) -> Optional[str]:
    """Validate one parsed manifest against its CRD schema, for its apiVersion.

    Returns an error string, or None if the manifest passed. The caller makes
    sure the manifest's (group, kind) is in `crds`.
    """
    kind = manifest.get("kind")
    group, _, version = str(manifest.get("apiVersion", "")).rpartition("/")
    versions = crds[(group, kind)]
    if version not in versions:
        return (f"{kind}: apiVersion {manifest.get('apiVersion')!r} is not served by its CRD "
                f"(serves {', '.join(f'{group}/{v}' for v in sorted(versions))})")
    err = _first_error(versions[version], manifest)
    return f"{kind} {err}" if err else None


# A line that is only `...`, or a comment that starts with `...` (`# ...`,
# `# ... your policies ...`), stands in for fields an example leaves out.
ELISION_RE = re.compile(r"^\s*(#\s*\.\.\..*|\.\.\.\s*)$", re.MULTILINE)
JSON_TYPES = {"array": list, "object": dict}


def is_config_file(doc: Any, config_validator, text: str = "") -> bool:
    """A whole standalone config file: a mapping with no `kind`, whose top-level
    keys are all config sections (binds, routes, llm, ...).

    Pages also show things that look like one but are not, and are skipped:
    - a fragment of one section, which has other top-level keys, or uses a
      section name for something else: a route's `policies:` mapping looks like
      the top-level `policies`, which is a list, and Docker Compose's
      `services:` mapping looks like the top-level `services` list;
    - an example that elides fields with `# ...`;
    - Helm values for the standalone chart, which nest the whole config under
      `config:`.
    """
    if not isinstance(doc, dict) or not doc or "kind" in doc or ELISION_RE.search(text):
        return False
    sections = config_validator.schema.get("properties", {})
    if not all(isinstance(k, str) and k in sections for k in doc):
        return False
    for key, value in doc.items():
        want = JSON_TYPES.get(sections[key].get("type"))
        if want is not None and value is not None and not isinstance(value, want):
            return False
    nested = doc.get("config")
    return not (isinstance(nested, dict) and any(k in sections for k in nested))


class Kubeconform:
    """Validate core Kubernetes kinds with kubeconform, one call per scenario.

    `-strict` rejects unknown fields, the same as _make_strict does for CRDs.
    `-ignore-missing-schemas` reports a kind it has no schema for (any CRD it
    was not given) as skipped, which the caller counts as unchecked.
    """

    def __init__(self, binary: str, kubernetes_version: Optional[str]):
        self.binary = binary
        self.kubernetes_version = kubernetes_version
        self._caches: Dict[int, str] = {}

    @property
    def cache(self) -> str:
        """A schema cache per process: parallel workers must not read a schema
        file another worker is still writing."""
        pid = os.getpid()
        if pid not in self._caches:
            self._caches[pid] = tempfile.mkdtemp(prefix="kubeconform-cache-")
        return self._caches[pid]

    def validate(self, manifests: List[dict]) -> List[Tuple[str, Optional[str]]]:
        """One (status, error) per manifest, in order. Status is "valid", "invalid"
        or "skipped"; a kubeconform error (for example, a schema it could not
        download) counts as invalid, so a broken run cannot pass."""
        if not manifests:
            return []
        with tempfile.TemporaryDirectory() as tmp:
            files = []
            for i, m in enumerate(manifests):
                f = Path(tmp) / f"{i}.yaml"
                f.write_text(yaml.safe_dump(m), encoding="utf-8")
                files.append(str(f))
            cmd = [self.binary, "-strict", "-ignore-missing-schemas", "-output", "json", "-verbose",
                   "-cache", self.cache]
            if self.kubernetes_version:
                cmd += ["-kubernetes-version", self.kubernetes_version]
            proc = subprocess.run(cmd + files, capture_output=True, text=True)
            try:
                resources = json.loads(proc.stdout or "{}").get("resources") or []
            except json.JSONDecodeError:
                return [("invalid", f"kubeconform failed: {proc.stderr.strip() or proc.stdout.strip()}")] * len(manifests)
            by_file = {Path(r.get("filename", "")).name: r for r in resources}
        results: List[Tuple[str, Optional[str]]] = []
        for i, m in enumerate(manifests):
            r = by_file.get(f"{i}.yaml")
            status = (r or {}).get("status", "")
            if status == "statusValid":
                results.append(("valid", None))
            elif status == "statusSkipped" or r is None and proc.returncode == 0:
                results.append(("skipped", None))
            else:
                errs = [e for e in (r or {}).get("validationErrors") or []
                        if not _is_placeholder(_value_at(m, [p for p in str(e.get("path", "")).split("/") if p]))]
                if status == "statusInvalid" and (r or {}).get("validationErrors") and not errs:
                    results.append(("valid", None))   # every error was on a shell variable
                    continue
                msg = "; ".join(f"at {e.get('path') or '(root)'}: {e.get('msg')}" for e in errs) or (r or {}).get("msg") \
                    or proc.stderr.strip() or "kubeconform reported no result"
                results.append(("invalid", f"{m.get('kind')} {msg}"))
        return results


def parse_versioned(values: List[str]) -> Dict[Optional[str], List[Path]]:
    """Map link version (e.g. "latest", "main") -> paths.

    Each value is either `PATH`, used for every version, or `VERSION=PATH`, used
    only for scenarios in that version tree. The None key holds the bare paths.
    """
    paths: Dict[Optional[str], List[Path]] = {}
    for value in values:
        version, sep, path = value.partition("=")
        if not sep or "/" in version:
            version, path = None, value
        paths.setdefault(version, []).append(Path(path).resolve())
    return paths


# Links never contribute blocks to a schema check (select_blocks takes them only
# from a step's own pages, and read_files leaves link-only pages out), and
# following them was over 80% of the run time.
SCHEMA_OPTIONS = {**DEFAULT_OPTIONS, "follow_internal_links": False}
# Trees where a page with nothing to check is a failure even under --versions.
# Not `main`: the docs hub's hidden `main` tree has pages, such as its release
# notes, that legitimately have nothing to check.
LIVE_VERSIONS = ("latest",)
LANGS = ("yaml", "yml", "sh", "bash", "shell")


# What a passed scenario reports in `extra_types`, in badge order: the kinds of
# thing this check validated on the scenario's own page.
PAGE_KINDS = ("kubernetes", "config", "helm")


@dataclass
class StepResult:
    """One source step, checked once however many scenarios share it."""
    errors: List[str] = field(default_factory=list)
    checked: int = 0
    unchecked_kinds: Set[str] = field(default_factory=set)
    unparsed: int = 0
    read: Set[Path] = field(default_factory=set)
    helm_checked: int = 0
    config_checked: int = 0   # of `checked`, the standalone config files; the rest are manifests
    dry_runs: int = 0         # of `checked`, the custom resources the API server also accepted or rejected


# Set in main(), before the pool forks, from --upstream-root and
# --upstream-versions: where a {{< rebase >}} shell's content comes from. Empty
# for a site with no shells.
_UPSTREAM: Dict[str, Any] = {}


def _extractor(repo_root: Path, main_rel: str, sources: List[Dict[str, Any]], version: str, mode: str,
               docs_tests_root: Optional[Path]) -> Extractor:
    definition = {
        "name": "schema-check",
        "main_file": main_rel,
        "context": {"version": version, "product": mode, "conditions": _UPSTREAM.get("conditions", [])},
        "options": SCHEMA_OPTIONS,
        "sources": sources,
        "output": {},
    }
    extractor = Extractor(repo_root=repo_root, definition=definition, docs_tests_root=docs_tests_root,
                          upstream_root=_UPSTREAM.get("root"), upstream_version_for=_UPSTREAM.get("versions"))
    extractor.walk()
    return extractor


def check_step(repo_root: Path, file: str, path: str, schemas: Schemas, docs_tests_root: Optional[Path],
               version: str, mode: str, page_wide: bool, kubeconform: Optional[Kubeconform] = None) -> StepResult:
    """Check one source step: the blocks tagged `path` on `file`, plus, when
    `page_wide`, every other visible block on that page."""
    res = StepResult()
    source_file = repo_root / file
    extractor = _extractor(repo_root, file, [{"file": file, "paths": [path]}], version, mode, docs_tests_root)
    res.read = extractor.read_files()
    blocks = [b for b in extractor.select_blocks() if not b.hidden and b.language in LANGS]
    # The badge says the resources and config files ON THIS PAGE were
    # checked, so check every visible block on the page itself, not only the
    # ones tagged for this scenario. A reader's copy is often untagged: on
    # standalone pages the functional test runs a hidden copy of the config
    # with --validate-only. Prerequisite pages (install, gateway setup) are
    # left to their own scenarios, so one bad block fails one page.
    if page_wide:
        selected = {(b.file_path, b.start_line) for b in blocks}
        result = extractor.file_cache.get(source_file.resolve())
        for b in (result.code_blocks if result else []):
            if not b.hidden and b.language in LANGS and (b.file_path, b.start_line) not in selected:
                selected.add((b.file_path, b.start_line))
                blocks.append(b)

    core: List[Tuple[str, dict]] = []   # (location, manifest) for kubeconform
    for block in blocks:
        loc = f"{source_file.relative_to(repo_root).as_posix()}:{block.start_line}"
        for doc_text in extract_yaml_documents(block.content):
            try:
                doc = yaml.safe_load(doc_text)
            except yaml.YAMLError:
                res.unparsed += 1
                continue
            # Only standalone pages have config files; a Helm values file on
            # a Kubernetes page can share a top-level key such as `config`.
            if mode == "standalone" and schemas.config is not None and is_config_file(doc, schemas.config, doc_text):
                res.checked += 1
                res.config_checked += 1
                err = _first_error(schemas.config, doc)
                if err:
                    res.errors.append(f"{loc}: config file {err}")
                continue
            if not isinstance(doc, dict) or "kind" not in doc:
                continue
            # Every Kubernetes object has an apiVersion. A `kind:` document
            # without one is something else, such as an agentgateway config
            # resource (`kind: llm.model`, `value: ...`) for `agctl standalone
            # apply`, so kubeconform must not see it.
            if "apiVersion" not in doc:
                res.unchecked_kinds.add(str(doc["kind"]))
                continue
            group = str(doc.get("apiVersion", "")).rpartition("/")[0]
            if (group, doc["kind"]) in schemas.crds:
                res.checked += 1
                err = check_manifest(doc, schemas.crds)
                # Only a manifest that passed its schema goes to the API
                # server, so one mistake is reported once.
                if not err and schemas.apiserver is not None:
                    res.dry_runs += 1
                    rejected = schemas.apiserver.dry_run(doc)
                    if rejected:
                        name = (doc.get("metadata") or {}).get("name")
                        err = f"{doc['kind']}{f' {name}' if name else ''} {rejected}"
                if err:
                    res.errors.append(f"{loc}: {err}")
            elif group and any(g == group for g, _ in schemas.crds):
                # The tree has CRDs in this group, but not this kind: a kind
                # that a later release added (kgateway's ListenerPolicy on a
                # 2.1.x page) or a typo. kubectl rejects it with "no matches for
                # kind", so it is a finding, not an unchecked kind.
                res.checked += 1
                known = sorted(str(k) for g, k in schemas.crds if g == group)
                res.errors.append(f"{loc}: kind {doc['kind']} does not exist in {group} "
                                  f"for this version (known: {', '.join(known)})")
            elif kubeconform is not None:
                core.append((loc, doc))
            else:
                res.unchecked_kinds.add(str(doc["kind"]))

    for (loc, doc), (status, err) in zip(core, kubeconform.validate([d for _, d in core]) if core else []):
        if status == "skipped":
            res.unchecked_kinds.add(str(doc["kind"]))
            continue
        res.checked += 1
        if err:
            res.errors.append(f"{loc}: {err}")

    if schemas.helm:
        page_rel = source_file.relative_to(repo_root).as_posix()
        res.helm_checked, findings = check_helm_blocks(blocks, schemas.helm, lambda b: f"{page_rel}:{b.start_line}")
        res.errors.extend(f"{f.loc}: {f.message}" for f in findings)
    return res


def page_read_files(repo_root: Path, doc_rel: str, version: str, mode: str,
                    docs_tests_root: Optional[Path]) -> Set[Path]:
    """The scenario's own page and whatever it reuses, for unattached_for."""
    return _extractor(repo_root, doc_rel, [], version, mode, docs_tests_root).read_files()


def _units(repo_root: Path, doc_file: Path, sources: List[Dict[str, str]], version: str):
    """The cache keys of one scenario's work: its page, then each source step."""
    doc_rel = doc_file.relative_to(repo_root).as_posix()
    mode = _mode_segment(doc_rel) or "kubernetes"
    yield ("page", doc_rel, version, mode)
    for src in sources:
        page_wide = (repo_root / src["file"]).resolve() == doc_file.resolve()
        yield ("step", src["file"], src["path"], version, mode, page_wide)


def _run_unit(unit, repo_root: Path, schemas: Schemas, docs_tests_root: Optional[Path],
              kubeconform: Optional[Kubeconform]):
    if unit[0] == "page":
        _, doc_rel, version, mode = unit
        return page_read_files(repo_root, doc_rel, version, mode, docs_tests_root)
    _, file, path, version, mode, page_wide = unit
    return check_step(repo_root, file, path, schemas, docs_tests_root, version, mode, page_wide, kubeconform)


def check_scenario(
    repo_root: Path,
    doc_file: Path,
    sources: List[Dict[str, str]],
    schemas: Schemas,
    docs_tests_root: Optional[Path],
    read: Optional[Set[Path]] = None,
    version: str = "main",
    kubeconform: Optional[Kubeconform] = None,
    cache: Optional[Dict[Any, Any]] = None,
) -> Tuple[List[str], int, List[str]]:
    """Run the 'schema' check across every source step of one test scenario.

    Returns the errors, the number of manifests and config files validated, and
    the kinds of thing checked on the scenario's own page, in PAGE_KINDS order.
    Prerequisite pages are checked but add no kinds: each row of the Verified
    badge speaks for the page it is on.
    `version` is the link version ("latest", "main") the extractor resolves
    version-gated content against. `read`, if given, collects every file the
    scenario's steps read, so the caller can tell whether markup that did not
    attach belongs to it. `cache` holds results of steps already checked, keyed
    by _units(); a step shared by many scenarios (install, gateway setup) is
    checked once. It must only ever see one set of schemas.

    Most steps are prerequisite pages (install, gateway setup) with nothing to
    check -- that's expected, not an error. The scenario fails if nothing
    anywhere in the chain was validated: a scenario of only kinds this run has
    no schema for would otherwise pass without checking anything.
    """
    cache = {} if cache is None else cache
    errors: List[str] = []
    checked = 0
    on_page = dict.fromkeys(PAGE_KINDS, 0)
    unchecked_kinds: Set[str] = set()
    unparsed = 0
    for unit in _units(repo_root, doc_file, sources, version):
        if unit not in cache:
            cache[unit] = _run_unit(unit, repo_root, schemas, docs_tests_root, kubeconform)
        result = cache[unit]
        if unit[0] == "page":
            if read is not None:
                read |= result
            continue
        if read is not None:
            read |= result.read
        errors.extend(result.errors)
        checked += result.checked
        if unit[5]:   # page_wide: this step is the scenario's own page
            on_page["kubernetes"] += result.checked - result.config_checked
            on_page["config"] += result.config_checked
            on_page["helm"] += result.helm_checked
        unchecked_kinds |= result.unchecked_kinds
        unparsed += result.unparsed

    if unparsed:
        logger.debug("%s: %d YAML document(s) did not parse and were not checked",
                     doc_file.relative_to(repo_root).as_posix(), unparsed)
    if checked == 0:
        found = f" (found only {', '.join(sorted(unchecked_kinds))}, which have no schema here)" if unchecked_kinds else ""
        # A manifest that does not parse is the usual cause when a page shows
        # one, for example a mis-indented line.
        broken = f"; {unparsed} YAML document(s) in it did not parse" if unparsed else ""
        errors.append(
            f"{doc_file.relative_to(repo_root).as_posix()}: found no recognizable custom "
            f"resource manifest or config file to validate anywhere in this scenario's source chain{found}{broken}"
        )
    return errors, checked, [k for k, n in on_page.items() if n]


def load_schemas(crd_paths: Dict[Optional[str], List[Path]],
                 config_paths: Dict[Optional[str], List[Path]],
                 helm_paths: Optional[Dict[Optional[str], List[Path]]] = None,
                 helm_overlay: Optional[Dict[str, Any]] = None) -> Dict[Optional[str], Schemas]:
    """One Schemas per version key. Bare paths apply to every version; a
    VERSION= path wins over a bare one for the same kind (or chart)."""
    helm_paths = helm_paths or {}
    for paths in list(crd_paths.values()) + list(config_paths.values()) + list(helm_paths.values()):
        for p in paths:
            if not p.exists():
                raise ValueError(f"{p} does not exist")
    for version, paths in config_paths.items():
        if len(paths) > 1:
            raise ValueError(f"--config-schema given twice for {version or 'every version'}")

    base = Schemas()
    for p in crd_paths.get(None, []):
        base.crds.update(load_crd_schemas(p))
    if None in config_paths:
        base.config = load_config_schema(config_paths[None][0])
    for p in helm_paths.get(None, []):
        chart = load_chart(p, helm_overlay)
        base.helm[chart.name] = chart
    by_version: Dict[Optional[str], Schemas] = {}
    if None in crd_paths or None in config_paths:
        by_version[None] = base
    for version in {v for v in list(crd_paths) + list(config_paths) + list(helm_paths) if v is not None}:
        s = Schemas(crds=dict(base.crds), config=base.config, helm=dict(base.helm))
        for p in crd_paths.get(version, []):
            s.crds.update(load_crd_schemas(p))
        if version in config_paths:
            s.config = load_config_schema(config_paths[version][0])
        for p in helm_paths.get(version, []):
            chart = load_chart(p, helm_overlay)
            s.helm[chart.name] = chart
        by_version[version] = s
    return by_version


# Set in main() before the pool forks, so workers inherit the loaded
# validators instead of pickling them.
_POOL: Dict[str, Any] = {}


def _pool_unit(unit):
    version = unit[2] if unit[0] == "page" else unit[3]
    schemas = _POOL["schemas"].get(version, _POOL["schemas"].get(None))
    return unit, _run_unit(unit, _POOL["repo_root"], schemas, _POOL["docs_tests_root"], _POOL["kubeconform"])


def run_units(units: List[Any], jobs: int) -> Dict[Any, Any]:
    """Every unit's result, `jobs` at a time. Units are independent; chunksize 1
    keeps a slow page from holding up a queue of others behind it."""
    if jobs <= 1 or len(units) < 2:
        return dict(_pool_unit(u) for u in units)
    # fork: workers start with the loaded schemas, and need no __main__ guard.
    with multiprocessing.get_context("fork").Pool(jobs) as pool:
        return dict(pool.imap_unordered(_pool_unit, units, chunksize=1))


def log_helm_summary(cache: Dict[Any, Any]) -> None:
    """How many sets of Helm values the run checked, across distinct steps."""
    checked = sum(r.helm_checked for u, r in cache.items() if u[0] == "step")
    if checked:
        logger.info("Helm values: %d set(s) of values checked against their chart", checked)
    dry_runs = sum(r.dry_runs for u, r in cache.items() if u[0] == "step")
    if dry_runs:
        logger.info("API server: %d custom resource(s) created as a dry run", dry_runs)


def parse_apiserver_versions(values: List[str]) -> Dict[Optional[str], Optional[str]]:
    """--apiserver-version values -> {tree or None: Kubernetes version}. None is the default."""
    out: Dict[Optional[str], Optional[str]] = {}
    for value in values:
        tree, sep, kube = value.partition("=")
        if sep:
            out[tree] = kube
        else:
            out[None] = value
    return out


# The API server an old release's CRDs fall back to when a newer server
# refuses them for CEL cost (see start_apiservers). kgateway 2.1 and 2.2 CRDs
# install on it; Gateway API v1.7 CRDs need a newer one, which is why it is
# only a fallback.
CEL_COST_FALLBACK_APISERVER = "1.31"


def start_apiservers(versions: Set[Optional[str]], crd_paths: Dict[Optional[str], List[Path]],
                     schemas_by_version: Dict[Optional[str], Schemas],
                     apiserver_versions: Dict[Optional[str], Optional[str]],
                     envtest_dir: Optional[str]) -> List[ApiServer]:
    """One API server per version tree in `versions`, with that tree's CRDs
    (the bare --crd-dir paths, then its own, as load_schemas merges them), at
    that tree's --apiserver-version or the default one.

    Newer API servers estimate CEL rule cost more strictly, so an old
    release's CRDs can be refused ("estimated rule cost exceeds budget") by
    the default server. No edit to the docs can fix that, so a tree with no
    version of its own is retried once on CEL_COST_FALLBACK_APISERVER. A tree
    pinned with TREE=VERSION is never retried."""
    binaries_for: Dict[Optional[str], Any] = {}
    servers: List[ApiServer] = []

    def start(version: Optional[str], kube: Optional[str]) -> None:
        if kube not in binaries_for:
            binaries_for[kube] = ensure_binaries(kube, envtest_dir)
        crds = load_crds(crd_paths.get(None, []) + (crd_paths.get(version, []) if version else []))
        server = ApiServer(binaries_for[kube], crds, version or "every version")
        servers.append(server)
        schemas_by_version[version].apiserver = server.start()

    try:
        for version in sorted(versions, key=lambda v: v or ""):
            pinned = version in apiserver_versions
            kube = apiserver_versions.get(version, apiserver_versions.get(None))
            try:
                start(version, kube)
            except RuntimeError as exc:
                if pinned or kube == CEL_COST_FALLBACK_APISERVER or "rule cost exceeds budget" not in str(exc):
                    raise
                servers.pop().stop()
                logger.info("API server for %s: its CRDs exceed the CEL cost budget of the %s server; "
                            "retrying on %s", version, kube or "default", CEL_COST_FALLBACK_APISERVER)
                start(version, CEL_COST_FALLBACK_APISERVER)
    except Exception:
        for s in servers:
            s.stop()
        raise
    return servers


def scaffold_into_copy(docs_tests_root: Path, pages: List[str], repo_root: Path,
                       config_schemas: Dict[Optional[str], List[Path]], args) -> Path:
    """Copy docs-tests to a temp dir and add the nightly scaffold's schema tests
    for any of `pages` that has none, so a PR checks a new page before its test
    exists. The caller's checkout is never changed. Returns the copy's root."""
    import atexit
    import scaffold_schema_tests  # imports this module; deferred to avoid a cycle at load time

    tmp = Path(tempfile.mkdtemp(prefix="docs-tests-scaffold-"))
    atexit.register(shutil.rmtree, tmp, True)
    copy = tmp / "docs-tests"
    shutil.copytree(docs_tests_root, copy, ignore=shutil.ignore_patterns(".git", "__pycache__", "out"))
    common = []
    for page in pages:
        common += ["--page", page]
    # Only used to recognize a whole standalone config file; latest is what PRs check.
    config = (config_schemas.get("latest") or config_schemas.get(None) or [None])[0]
    if config:
        common += ["--config-schema", str(config)]
    if args.upstream_root:
        common += ["--upstream-root", args.upstream_root, "--upstream-versions", args.upstream_versions]
    for condition in args.condition:
        common += ["--condition", condition]
    # The products' content roots do not overlap in any consuming repo, so try
    # each product whose root holds one of the pages.
    for product_dir in sorted((copy / "products").iterdir()):
        roots = set()
        for manifest in product_dir.glob("*/tests.yaml"):
            data = yaml.safe_load(manifest.read_text(encoding="utf-8")) or {}
            roots.add(str(data.get("content_root") or "content/docs").split("{")[0].strip("/") + "/")
        if not any(page.startswith(root) for page in pages for root in roots):
            continue
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = scaffold_schema_tests.main(
                ["--repo", str(repo_root), "--product", product_dir.name, "--docs-tests-root", str(copy), *common])
        for line in out.getvalue().splitlines():
            logger.info("scaffold (%s): %s", product_dir.name, line)
        if code:
            raise RuntimeError(f"scaffold_schema_tests.py exited {code} for {product_dir.name}")
    return copy


def main() -> int:
    parser = argparse.ArgumentParser(
        description="'schema'-type doc test: validate documented resources and config against "
        "their real schemas, no cluster involved."
    )
    parser.add_argument("--repo-root", default=".", help="Workspace root")
    parser.add_argument(
        "--crd-dir",
        required=True,
        action="append",
        metavar="[VERSION=]PATH",
        help="Directory of CRD YAML manifests, or a single YAML file of them, to validate "
        "against (e.g. agentgateway/agentgateway's "
        "controller/install/helm/agentgateway-crds/templates, or Gateway API's "
        "experimental-install.yaml). Repeatable. VERSION=PATH applies to scenarios in that "
        "link-version tree only (e.g. latest=agw-latest/..., main=agw-main/...), so each tree "
        "is checked against the release it documents. A bare PATH applies to every version. "
        "A scenario whose version has neither fails.",
    )
    parser.add_argument(
        "--config-schema",
        action="append",
        default=[],
        metavar="[VERSION=]FILE",
        help="JSON schema for the standalone config file (agentgateway/agentgateway's "
        "schema/config.json), checked on standalone pages only. Same VERSION= form as --crd-dir.",
    )
    parser.add_argument(
        "--helm-chart",
        action="append",
        default=[],
        metavar="[VERSION=]DIR",
        help="Chart directory (with Chart.yaml) whose values pages set, such as agentgateway/agentgateway's "
        "controller/install/helm/agentgateway. Repeatable, same VERSION= form as --crd-dir. A value a page "
        "sets that the chart does not have, or of another type than its default, fails the scenario.",
    )
    parser.add_argument(
        "--helm-overlay",
        default=None,
        metavar="FILE",
        help="YAML of chart name -> {open: [dotted.path, ...]}: values whose contents are not checked, "
        "beyond what the chart itself shows (e.g. products/agentgateway/helm-values.yaml in docs-tests).",
    )
    parser.add_argument(
        "--kubeconform",
        default=None,
        metavar="PATH",
        help="kubeconform binary. When given, core Kubernetes kinds (Service, Deployment, ...) "
        "are validated against the Kubernetes OpenAPI schema; otherwise they are not checked.",
    )
    parser.add_argument(
        "--kubernetes-version",
        default=None,
        help="Kubernetes version for kubeconform's schemas, e.g. 1.36.0 (default: kubeconform's).",
    )
    parser.add_argument(
        "--apiserver",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Also create each custom resource that passes its CRD schema as a dry run on a bare "
        "Kubernetes API server (envtest's etcd and kube-apiserver, no nodes) with the same CRDs, so "
        "CRD CEL rules are checked. On by default, because the static check ignores CEL rules and "
        "every consumer should get them without opting in. Needs openssl and curl. The binaries are "
        "downloaded once and cached. --no-apiserver skips it, for a quick local check.",
    )
    parser.add_argument(
        "--apiserver-version",
        action="append",
        default=[],
        metavar="[TREE=]VERSION",
        help="Kubernetes version of the --apiserver server, e.g. 1.36 (its newest patch). Default: the "
        "newest envtest release. It is not --kubernetes-version on purpose: CRDs can use CEL functions "
        "that only newer API servers compile, such as Gateway API v1.7's format library, which an "
        "older server refuses to install. Repeatable: TREE=VERSION sets it for one version tree, for "
        "example 2.1.x=1.31, because an old release's CRDs can exceed the CEL cost budget of a newer "
        "server while a newer tree's CRDs need one. A bare VERSION applies to every other tree. A tree "
        "with no version of its own whose CRDs the server refuses for CEL cost is retried once on 1.31.",
    )
    parser.add_argument(
        "--envtest-dir",
        default=None,
        metavar="DIR",
        help="Directory with envtest's etcd and kube-apiserver, for --apiserver, instead of "
        "downloading them (default: $KUBEBUILDER_ASSETS if set).",
    )
    parser.add_argument(
        "--docs-tests-root",
        default=None,
        help="Path to a docs-tests checkout, for {{< doc-test file=\"...\" >}} external content.",
    )
    parser.add_argument(
        "--upstream-root",
        default=None,
        help="Checkout of the repo this site rebases its content from, as in doc_test_run.py. "
        "Without it a {{< rebase >}} shell has nothing to check.",
    )
    parser.add_argument(
        "--upstream-versions",
        default=None,
        metavar="JSON",
        help="Which upstream version directory feeds each of this site's versions, as in "
        "doc_test_run.py (e.g. '{\"latest\": \"main\"}'). Required with --upstream-root.",
    )
    parser.add_argument(
        "--condition",
        action="append",
        default=[],
        metavar="NAME",
        help="Also match conditional-text gates that name NAME, as in doc_test_run.py. Repeatable.",
    )
    parser.add_argument(
        "--versions",
        nargs="+",
        default=None,
        metavar="VERSION",
        help="Version trees to check, in place of the ones the functional tests run in (latest and "
             "main, or a manifest's `versions:`). Use it to check frozen release trees, such as "
             "2.3.x, which functional runs leave out. Give each one its own --crd-dir VERSION=PATH.",
    )
    parser.add_argument("--docs-glob", default="content/docs/**/*.md", help="Glob to discover markdown docs")
    parser.add_argument("--file", nargs="+", default=None, metavar="FILE", help="Only check test scenarios declared on these file(s)")
    parser.add_argument(
        "--report-file",
        default=None,
        help="Write a YAML report in the same shape doc_test_run.py writes, so it merges into the "
        "same aggregation/Slack pipeline (e.g. out/tests/generated/schema-results.yaml).",
    )
    parser.add_argument(
        "--annotation-report",
        action="append",
        default=[],
        metavar="PATH",
        help="Report from `annotations.py attach --report` (repeatable). A scenario that would "
             "select markup which did not attach is skipped with a warning; otherwise it would "
             "check fewer manifests than it claims, or fail for finding none.",
    )
    parser.add_argument(
        "--scaffold",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="With --file: a listed page with no test yet, such as one a pull request adds, is checked "
             "with the schema test the nightly scaffold would add (scaffold_schema_tests.py), written to "
             "a temp copy of docs-tests only. --no-scaffold checks only existing tests.",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=os.cpu_count() or 1,
        help="Steps to check in parallel (default: the number of CPUs). 1 runs everything in this process.",
    )
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s: %(message)s", stream=sys.stderr)

    if yaml is None:
        logger.error("PyYAML is required. Install it with: pip install pyyaml")
        return 1
    if jsonschema is None:
        logger.error("jsonschema is required. Install it with: pip install jsonschema")
        return 1

    repo_root = Path(args.repo_root).resolve()
    docs_tests_root = resolve_docs_tests_root(args.docs_tests_root)
    _UPSTREAM.clear()
    _UPSTREAM["conditions"] = args.condition
    if args.upstream_root:
        if not args.upstream_versions:
            # Same rule as doc_test_run.py: a shell with no version map expands
            # to nothing, and would fail for the wrong reason.
            logger.error("--upstream-root was given without --upstream-versions.")
            return 1
        try:
            _UPSTREAM["versions"] = json.loads(args.upstream_versions)
        except json.JSONDecodeError as exc:
            logger.error("--upstream-versions is not valid JSON: %s", exc)
            return 1
        _UPSTREAM["root"] = Path(args.upstream_root).resolve()
    try:
        overlay = load_overlay(Path(args.helm_overlay)) if args.helm_overlay else None
        crd_paths = parse_versioned(args.crd_dir)
        schemas_by_version = load_schemas(crd_paths, parse_versioned(args.config_schema),
                                          parse_versioned(args.helm_chart), overlay)
    except ValueError as exc:
        logger.error("%s", exc)
        return 1
    for version, s in sorted(schemas_by_version.items(), key=lambda kv: kv[0] or ""):
        logger.info("Schemas for %s: %d CRD kind(s) (%s); standalone config schema: %s; Helm charts: %s",
                    version or "every version", len(s.crds), ", ".join(sorted(k for _, k in s.crds)),
                    "yes" if s.config is not None else "no", ", ".join(sorted(s.helm)) or "none")
        for chart in s.helm.values():
            for path in chart.stale_overlay:
                # An entry for a value the chart no longer has, or already doesn't check.
                logger.warning("--helm-overlay: %s has no checked value '%s' (%s); remove the entry",
                               chart.name, path, version or "every version")
    kubeconform = Kubeconform(args.kubeconform, args.kubernetes_version) if args.kubeconform else None

    if args.file and args.scaffold:
        pages = [(Path(f) if Path(f).is_absolute() else repo_root / f).resolve() for f in args.file]
        pages = [p.relative_to(repo_root).as_posix() for p in pages if p.is_relative_to(repo_root)]
        try:
            docs_tests_root = scaffold_into_copy(docs_tests_root, pages, repo_root,
                                                 parse_versioned(args.config_schema), args)
        except (RuntimeError, OSError, ValueError) as exc:
            logger.error("scaffolding tests for new pages: %s", exc)
            return 1

    test_cases, _, _, _ = build_test_cases(
        repo_root, args.docs_glob, generated_dir=repo_root / "out/tests/generated",
        docs_tests_root=docs_tests_root, versions=args.versions,
    )
    if args.file:
        # Filter the full discovery rather than reading each file's front
        # matter: most scenarios are declared in the manifests, and reading
        # only front matter found none of them.
        wanted = {(repo_root / f if not Path(f).is_absolute() else Path(f)).resolve() for f in args.file}
        test_cases = [tc for tc in test_cases if Path(tc.document).resolve() in wanted]

    schema_cases = [tc for tc in test_cases if tc.type == "schema"]
    if not schema_cases:
        logger.info("No 'schema'-type scenarios found.")
        if args.report_file:
            write_report(Path(args.report_file), [], {})
        return 0

    # Check every distinct step once, in parallel, then assemble each scenario
    # from the results. Scenarios share most of their steps (install, gateway
    # setup), so this is far less work than checking scenario by scenario.
    units: Dict[Any, None] = {}
    used: Set[Optional[str]] = set()
    for tc in schema_cases:
        version = infer_version_from_sources(tc.sources, "main")
        if schemas_by_version.get(version, schemas_by_version.get(None)) is not None:
            units.update(dict.fromkeys(_units(repo_root, tc.document, tc.sources, version)))
            used.add(version if version in schemas_by_version else None)
    servers: List[ApiServer] = []
    if args.apiserver:
        try:
            servers = start_apiservers(used, crd_paths, schemas_by_version, parse_apiserver_versions(args.apiserver_version),
                                       args.envtest_dir)
        except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
            logger.error("--apiserver: %s", exc)
            return 1
    _POOL.update(repo_root=repo_root, schemas=schemas_by_version, docs_tests_root=docs_tests_root,
                 kubeconform=kubeconform)
    logger.info("Checking %d distinct step(s) for %d scenario(s), %d at a time",
                len(units), len(schema_cases), max(1, args.jobs))
    try:
        cache = run_units(list(units), args.jobs)
    finally:
        for s in servers:
            s.stop()

    unattached = load_annotation_reports(args.annotation_report)
    exit_code = 0
    test_results: Dict[str, Dict] = {}
    skipped: Dict[str, Dict[str, Any]] = {}
    for tc in schema_cases:
        doc_rel = tc.document.relative_to(repo_root).as_posix()
        key = f"{doc_rel}::{tc.name}"
        read: Set[Path] = set()
        # The same lookup doc_test_run.py makes for functional runs: the version
        # dir of the scenario's sources, so a latest/ page resolves its gates
        # and picks its schemas as latest, not main.
        version = infer_version_from_sources(tc.sources, "main")
        schemas = schemas_by_version.get(version, schemas_by_version.get(None))
        if schemas is None:
            errors = [f"{doc_rel}: no CRD schemas for version '{version}'; pass --crd-dir {version}=PATH"]
            checked, page_kinds = 0, []
        else:
            errors, checked, page_kinds = check_scenario(repo_root, tc.document, tc.sources, schemas, docs_tests_root,
                                             read, version, kubeconform, cache)
        missing = unattached_for(tc, read, unattached)
        if missing:
            skipped[key] = {"markup": [
                {"page": m.page.as_posix(), "kind": m.kind, "paths": ",".join(sorted(m.selectors)), "reason": m.reason}
                for m in missing
            ]}
            logger.warning("SKIPPED: %s: %d piece(s) of its test markup did not attach (needs update)", key, len(missing))
            continue
        # With --versions (frozen release trees), a page whose objects are all
        # version-gated out of this tree has nothing to check: the feature is not
        # in that release. In the live trees the same result means the scenario's
        # type no longer fits its page, so there it stays a failure. `latest` is
        # always live, even when --versions names it: the docs hub passes
        # `--versions latest main` to add its hidden `main` tree, and before
        # this a `latest` page whose only block stopped parsing passed silently.
        if (args.versions and version not in LIVE_VERSIONS and schemas is not None
                and checked == 0 and len(errors) == 1):
            logger.info("NOT APPLICABLE: %s: nothing to check in %s", key, version)
            continue
        if errors:
            exit_code = 1
            logger.error("FAILED: %s", key)
            for err in errors:
                logger.error("  %s", err)
            test_results[key] = {"status": "failed", "checks": [], "error": "\n".join(errors), "type": "schema"}
        else:
            logger.info("PASSED: %s (%s, %d resource(s) checked)", key, version, checked)
            test_results[key] = {"status": "passed", "checks": [], "type": "schema"}
            # What this check found on the page: Kubernetes manifests, config
            # files, Helm values. doc_test_inject_status.py lists them in the
            # page's test_types, so the badge names each one, not "schema".
            if page_kinds:
                test_results[key]["extra_types"] = page_kinds

    log_helm_summary(cache)

    write_job_summary(skipped)
    if args.report_file:
        tested_documents = sorted({tc.document.relative_to(repo_root).as_posix() for tc in schema_cases})
        write_report(Path(args.report_file), tested_documents, test_results, skipped=skipped)

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
