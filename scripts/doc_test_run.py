#!/usr/bin/env python3

import argparse
import json
import logging
import os
import platform
import hashlib
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

try:
    import yaml  # type: ignore[import-not-found]
except ModuleNotFoundError:
    yaml = None

from doc_test_extract import Extractor, resolve_docs_tests_root

logger = logging.getLogger(__name__)

DEFAULT_OPTIONS = {
    "follow_reuse": True,
    "follow_include": True,
    "follow_internal_links": True,
    "skip_tabs_without_paths": True,
    "max_depth": 8,
}


@dataclass
class TestCase:
    document: Path
    name: str
    sources: List[Dict[str, Any]]
    script_path: Path
    manifest_path: Path
    type: str = "functional"
    # The OS the scenario runs on. Every scenario runs on Linux in a kind
    # cluster unless its manifest entry names another runner; a non-Linux
    # scenario runs its script directly, with no cluster (hosted macOS and
    # Windows runners have no Docker).
    runner: str = "linux"
    # bash, or pwsh for a page written in PowerShell (a Windows install guide).
    # A pwsh scenario is generated as one .ps1 script and run with `pwsh -File`.
    shell: str = "bash"
    # Assert each page command's HTTP status against the example output shown
    # after it (see doc_test_extract.build_script). Opt-in per scenario.
    check_output: bool = False


RUNNERS = ("linux", "macos", "windows")
# The test types a scenario can declare. A `type:` outside this list is an
# error, so a leftover or misspelled type fails loudly instead of being skipped.
TEST_TYPES = ("schema", "functional")
SHELLS = ("bash", "pwsh")


def script_command(test_case: "TestCase") -> List[str]:
    """The command that runs a scenario's generated script."""
    if test_case.shell == "pwsh":
        return ["pwsh", "-NoProfile", "-NonInteractive", "-File", test_case.script_path.as_posix()]
    # DOC_TEST_BASH names the bash to use. On Windows, set it to Git Bash: a
    # bare `bash` can resolve to the WSL launcher in System32 first.
    return [os.environ.get("DOC_TEST_BASH") or "bash", test_case.script_path.as_posix()]


def host_runner() -> str:
    """This machine's runner name, in the terms a manifest `runner:` uses."""
    return {"Darwin": "macos", "Windows": "windows"}.get(platform.system(), "linux")


def parse_front_matter(markdown_path: Path) -> Dict:
    if yaml is None:
        raise RuntimeError("PyYAML is required. Install it with: pip install pyyaml")

    text = markdown_path.read_text(encoding="utf-8")
    match = re.match(r"^---\n(.*?)\n---\n", text, re.DOTALL)
    if not match:
        return {}
    front_matter = match.group(1)
    data = yaml.safe_load(front_matter) or {}
    if not isinstance(data, dict):
        return {}
    return data


def sanitize_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def infer_version_from_sources(sources: List[Dict[str, Any]], fallback: str) -> str:
    """Extract the link-version token (e.g. 'latest', 'main') from source file paths.

    Source files live under paths like:
      content/docs/kubernetes/latest/install/helm.md
      content/docs/kubernetes/main/security/cors.md

    The segment after the product directory (kubernetes/standalone) is the
    link version used inside {{< version include-if="..." >}} blocks.

    Other modes fall back to the content/docs/<mode>/<version>/ layout: kgateway
    puts its docs under content/docs/envoy/, which the named-mode pattern
    misses. Before that fallback every kgateway page got the --version default
    (2.2.x), so latest and main both rendered the 2.2.x install commands.
    """
    pattern = re.compile(r"(?:kubernetes|standalone)/([^/]+)/")
    for src in sources:
        file_path = src.get("file", "")
        m = pattern.search(file_path)
        if m:
            return m.group(1)
    for src in sources:
        segment = _version_segment(src.get("file", ""))
        if segment:
            return segment
    # A site that names its trees by release and has no mode folder
    # (content/en/kgateway/2.4.x/): the first segment that is a version.
    release = re.compile(r"^(latest|main|\d+\.\d+\.x)$")
    for src in sources:
        segment = next((p for p in src.get("file", "").split("/") if release.match(p)), "")
        if segment:
            return segment
    return fallback


def version_path_tokens(doc_rel_path: str) -> Dict[str, str]:
    """Build the path-substitution tokens for a page's `test:` metadata.

    Derived from the declaring page's repo-relative path
    (e.g. "content/docs/standalone/main/configuration/backends.md"):

      ${version}     -> the version dir segment, e.g. "main" / "latest"
      ${versionRoot} -> the prefix up to and including the version dir,
                        e.g. "content/docs/standalone/main"

    These let `file:` values reference paths without hardcoding the version
    directory, which rotates every release. Resolution is anchored to the page
    that declares the test, so a page copied from main/ to latest/ needs no
    metadata edit. Entries that intentionally target another version just write
    the literal path (no token). Returns an empty dict for paths that don't
    match the content/docs/<section>/<version>/ layout, leaving `file:`
    unchanged.

    The ${...} syntax (not {...}) is deliberate: a YAML value starting with
    "{" is parsed as a flow mapping, so a leading {versionRoot} would be a
    parse error unless quoted. A leading "$" is a plain scalar, so ${versionRoot}
    is valid unquoted at the start of a `file:` value.
    """
    parts = doc_rel_path.replace("\\", "/").split("/")
    try:
        idx = parts.index("docs")
        section = parts[idx + 1]
        version = parts[idx + 2]
    except (ValueError, IndexError):
        return {}
    if section not in ("kubernetes", "standalone"):
        return {}
    version_root = "/".join(parts[: idx + 3])
    return {"${versionRoot}": version_root, "${version}": version}


def build_test_cases_from_file(
    repo_root: Path,
    md_file: Path,
    generated_dir: Path,
    filter_test_name: Optional[str] = None,
) -> Tuple[List[TestCase], List[str]]:
    """Build test cases from a single markdown file, optionally filtered to one test name."""
    test_cases: List[TestCase] = []
    tested_documents: List[str] = []

    if not md_file.is_file():
        return test_cases, tested_documents

    metadata = parse_front_matter(md_file)
    tests = metadata.get("test")
    if tests == "skip":
        tested_documents.append(md_file.relative_to(repo_root).as_posix())
        return test_cases, tested_documents
    if not isinstance(tests, dict) or not tests:
        return test_cases, tested_documents

    rel_doc = md_file.relative_to(repo_root).as_posix()
    tested_documents.append(rel_doc)

    doc_slug = sanitize_name(str(md_file.relative_to(repo_root).with_suffix("")))
    for test_name, entries in tests.items():
        if not isinstance(test_name, str) or not test_name:
            continue
        # A multi-type scenario's individual TestCases are named "test_name::type"
        # (see effective_name below) -- filter_test_name may be either the bare
        # scenario name (selects every declared type) or one specific "name::type".
        # The exact effective_name match happens per-type below, once test_types is
        # known; this is just a cheap early skip for scenarios that can't match at all.
        if filter_test_name and filter_test_name != test_name and not filter_test_name.startswith(f"{test_name}::"):
            continue

        # A scenario is either a bare list of {file, path} steps (legacy form,
        # implicitly "functional" -- every test written before this typing existed
        # already applies real config and asserts on real behavior, which is what
        # "functional" means) or a dict with an explicit `type:` alongside `steps:`.
        # `type:` also accepts a list (e.g. `[schema, functional]`) so one scenario's
        # steps can be validated more than one way without duplicating the whole
        # `steps:` chain into a second, separate scenario -- see test_types below.
        raw_type: Any = "functional"
        if isinstance(entries, dict):
            raw_type = entries.get("type", "functional")
            entries = entries.get("steps")
        if not isinstance(entries, list):
            continue

        test_types = raw_type if isinstance(raw_type, list) else [raw_type]
        test_types = [t for t in test_types if isinstance(t, str) and t]
        if not test_types:
            continue
        unknown = [t for t in test_types if t not in TEST_TYPES]
        if unknown:
            raise RuntimeError(
                f"{rel_doc}: test '{test_name}' has `type: {', '.join(unknown)}`; use {' or '.join(TEST_TYPES)}."
            )

        sources: List[Dict[str, Any]] = []
        tokens = version_path_tokens(rel_doc)
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            source_path = entry.get("path")
            if not source_path:
                continue
            # `file` defaults to the page that declares the test, and supports
            # ${version}/${versionRoot} placeholders resolved against that page's
            # path. This lets entries reference a path without hardcoding the
            # version dir (which rotates every release), so a page copied from
            # main/ to latest/ needs no metadata edit -- the version context is
            # still inferred from the resolved path. Entries that intentionally
            # point at another version (e.g. a latest/ page reusing main/'s code
            # blocks) just write the literal path with no token.
            source_file = entry.get("file") or rel_doc
            for token, value in tokens.items():
                source_file = source_file.replace(token, value)
            source: Dict[str, object] = {"file": source_file, "path": source_path}
            # Optional: names the hidden assertion content directly (docs-tests-relative
            # paths, in order) instead of requiring an inline {{< doc-test file="..." >}}
            # shortcode in the page body for this path. See doc_test_extract.py's
            # external_asserts_by_file / _synthesize_assert_blocks.
            assert_files = entry.get("assert")
            if assert_files:
                source["assert"] = assert_files
            sources.append(source)

        if not sources:
            continue

        # A single-type scenario keeps its plain name (and therefore its existing
        # script/manifest filenames and report key) unchanged, for backward
        # compatibility with every scenario declared before list-form `type:`
        # existed. A multi-type scenario gets one TestCase per type, distinguished
        # by a `name::type` suffix -- sanitize_name() turns e.g. "rewrite::schema"
        # into "rewrite-schema", the exact filename shape already used by the
        # existing hand-written `<name>-schema` scenarios, so this is consistent
        # with the established convention rather than inventing a new one.
        for test_type in test_types:
            effective_name = test_name if len(test_types) == 1 else f"{test_name}::{test_type}"
            if filter_test_name and filter_test_name not in (test_name, effective_name):
                continue
            test_slug = sanitize_name(effective_name)
            script_name = f"{doc_slug}-{test_slug}.sh"
            manifest_name = f"{doc_slug}-{test_slug}.manifest.json"

            test_cases.append(
                TestCase(
                    document=md_file,
                    name=effective_name,
                    sources=sources,
                    script_path=generated_dir / script_name,
                    manifest_path=generated_dir / manifest_name,
                    type=test_type,
                )
            )

    return test_cases, sorted(set(tested_documents))


def _version_key(doc_path: str) -> str:
    """Extract 'product/version' from a path like content/docs/kubernetes/main/..."""
    parts = doc_path.replace("\\", "/").split("/")
    try:
        idx = parts.index("docs")
        return "/".join(parts[idx + 1 : idx + 3])
    except (ValueError, IndexError):
        return "unknown"


# The only version directories that are tested. The frozen release trees
# (1.0.x, 1.3.x, …) pin chart versions that no longer install: Kubernetes
# tightened its CEL validation cost estimator, so the v1.3.1 CRDs are now
# rejected with "estimated rule cost exceeds budget", and no edit to the
# guides can change that. Both discovery paths have to agree on this, or a
# PR touching every version root pulls in hundreds of tests that a scheduled
# run never executes and that cannot be made to pass.
TESTED_VERSIONS = ("latest", "main")


def tested_versions(manifest: Dict[str, Any], repo_root: Optional[Path] = None,
                    override: Optional[Sequence[str]] = None) -> Tuple[str, ...]:
    """The version trees one manifest's scenarios run in.

    `override` replaces both defaults below. Only the schema check passes it
    (`--versions`), to check frozen release trees too: a schema test needs no
    cluster, so the CEL cost problem that keeps frozen trees out of functional
    runs does not apply. Functional runs never pass it.

    TESTED_VERSIONS unless the manifest names its own with `versions:`. A site
    whose trees are named by release (the enterprise kgateway hub: 2.4.x, 2.5.x)
    has no `latest` or `main` directory, so it lists them.

    `latest` in that list is resolved through the site's Hugo config, named by
    `version_config:` (a TOML file in the content repo): its `defaultVersion`,
    the tree the site's root URL redirects to. That way the manifest does not
    go stale when the site's current release moves on. The site's doc-test
    workflow picks the version under test from the same field.
    """
    if override:
        return tuple(str(v) for v in override)
    versions = manifest.get("versions")
    if not versions:
        return TESTED_VERSIONS
    out = []
    for v in (str(v) for v in versions):
        if v == "latest" and manifest.get("version_config") and repo_root is not None:
            v = _default_version(repo_root / str(manifest["version_config"])) or v
        out.append(v)
    return tuple(out)


def _default_version(config: Path) -> Optional[str]:
    """`params.defaultVersion` from a site's Hugo TOML config, or None."""
    import tomllib

    try:
        with config.open("rb") as f:
            value = (tomllib.load(f).get("params") or {}).get("defaultVersion")
    except (OSError, tomllib.TOMLDecodeError):
        return None
    return str(value).strip() if value else None


def version_root(content_root: str, mode: str, version: str) -> str:
    """The repo-relative folder of one version tree, without a trailing slash.

    <content_root>/<mode>/<version> by default. A site with no mode folder
    writes where the version goes in content_root itself, as in
    `content_root: content/en/kgateway/{version}`.
    """
    content_root = content_root.strip("/")
    if "{version}" in content_root:
        return content_root.replace("{mode}", mode).replace("{version}", version)
    return f"{content_root}/{mode}/{version}"


def manifest_version_roots(
    repo_root: Path,
    docs_tests_root: Optional[Path],
    versions: Optional[Sequence[str]] = None,
) -> Dict[str, str]:
    """{version root: coverage label} for every manifest version tree this repo has.

    The coverage count has to use the same trees the manifests run in. Counting
    only content/docs/<mode>/{latest,main}/ left the docs hub with no pages at
    all (its trees are content/en/kgateway/2.4.x/ and
    content/en/agentgateway/<mode>/latest/), so its Slack post had no coverage
    line. The label drops `content/` and the next folder (`docs`, or a language
    such as `en`): kubernetes/latest, kgateway/2.4.x,
    agentgateway/kubernetes/latest.
    """
    roots: Dict[str, str] = {}
    try:
        manifests = load_test_manifests(docs_tests_root)
    except RuntimeError:
        return roots
    for _mpath, mode, data in manifests:
        content_root = str(data.get("content_root") or "content/docs").strip("/")
        for version in tested_versions(data, repo_root, override=versions):
            root = version_root(content_root, mode, version)
            if (repo_root / root).is_dir():
                parts = root.split("/")
                roots[root] = "/".join(parts[2:]) if parts[0] == "content" and len(parts) > 2 else root
    return roots


def version_label(doc_path: str, roots: Dict[str, str]) -> str:
    """The coverage label of the deepest version root holding doc_path, or ""."""
    best = ""
    for root in roots:
        if doc_path.startswith(root + "/") and len(root) > len(best):
            best = root
    return roots[best] if best else ""


def manifest_tree_roots(repo_root: Path, docs_tests_root: Optional[Path],
                        versions: Optional[Sequence[str]] = None) -> List[Tuple[str, str]]:
    """[(repo-relative tree prefix, 'parent/version' key)] for every tested tree
    that a manifest names, from its content_root, mode, and versions.

    _version_segment and _version_key know only the content/docs/<mode>/<version>/
    layout. A site that sets content_root (kagent's content/kagent/{version}, the
    hub's content/en/agentgateway/<mode>/<version>) matched nothing, so its page
    totals and untested-page list came out empty. The key names the folder above
    the version, as _version_key does: kagent/latest, kubernetes/main.
    """
    roots: List[Tuple[str, str]] = []
    for _mpath, mode, data in load_test_manifests(docs_tests_root):
        content_root = str(data.get("content_root") or "content/docs").strip("/")
        for version in tested_versions(data, repo_root, versions):
            prefix = version_root(content_root, mode, version)
            parent = prefix.rsplit("/", 2)[-2] if prefix.count("/") >= 1 else ""
            roots.append((prefix + "/", f"{parent}/{version}"))
    return roots


def tested_tree_key(rel: str, roots: Sequence[Tuple[str, str]],
                    versions: Optional[Sequence[str]] = None) -> Optional[str]:
    """The 'parent/version' key of the tested tree a repo-relative page is in, or
    None when the page is in no tested tree (a frozen tree, or no tree at all)."""
    rel = rel.replace("\\", "/")
    if _version_segment(rel) in (tuple(versions) if versions else TESTED_VERSIONS):
        return _version_key(rel)
    for prefix, key in roots:
        if rel.startswith(prefix):
            return key
    return None


# A folder that names a version tree: latest, main, 2.4.x, or 2026.11.1.
VERSION_DIR_RE = re.compile(r"^(latest|main|\d+\.\d+\.(x|\d+))$")


def untested_tree_key(rel: str, roots: Sequence[Tuple[str, str]]) -> Optional[str]:
    """The 'parent/version' key of the version tree a page is in, when no manifest
    tests that tree, or None (a tested tree, or not a versioned page).

    `roots` is manifest_tree_roots(): a manifest's `versions:` decides what is
    tested, and its content_root says where the other trees are.
    """
    rel = rel.replace("\\", "/")
    if tested_tree_key(rel, roots) is not None:
        return None
    if _version_segment(rel):
        return _version_key(rel)
    for prefix, _key in roots:
        parent = prefix.rstrip("/").rsplit("/", 1)[0]
        if rel.startswith(parent + "/"):
            version, _, page = rel[len(parent) + 1:].partition("/")
            if page and VERSION_DIR_RE.match(version):
                return f"{parent.rsplit('/', 1)[-1]}/{version}"
    return None


def _mode_segment(doc_path: str) -> str:
    """Extract the deployment mode ('kubernetes', 'standalone') from a doc path.

    A site with its own content_root (content/en/agentgateway/<mode>/...) has
    no `docs` segment, so the mode is the first segment that names one.
    """
    parts = doc_path.replace("\\", "/").split("/")
    try:
        idx = parts.index("docs")
    except ValueError:
        return next((p for p in parts if p in ("kubernetes", "standalone")), "")
    return parts[idx + 1] if len(parts) > idx + 1 else ""


def _version_segment(doc_path: str) -> str:
    """Extract the version directory ('main', '1.3.x') from a doc path.

    Returns "" for paths outside the content/docs/<product>/<version>/ layout.
    """
    parts = doc_path.replace("\\", "/").split("/")
    try:
        idx = parts.index("docs")
    except ValueError:
        return ""
    return parts[idx + 2] if len(parts) > idx + 2 else ""



# ---------------------------------------------------------------------------
# Manifest discovery
#
# A scenario can be declared here, in this repo, instead of in the consuming
# page's front matter. See products/<product>/<mode>/tests.yaml.
#
# A manifest entry is keyed by the assets/ file its page reuses, not by the
# page's own path, and ONE entry covers every live version root. That is the
# point: over the seven weeks after agentgateway/website#920 opened,
# content/docs/ churned 89% while assets/agw-docs/ churned 2%, and a page-keyed
# definition would have needed fixing on nearly every page.
#
# Manifests and front matter coexist. A scenario named by a manifest WINS: the
# front-matter copy of the same (mode, name) is ignored rather than producing a
# second, duplicate test case. That is what makes the migration incremental --
# an area can move to a manifest, be verified, and have its front matter
# stripped later as pure cleanup, with no window where tests run twice.
MANIFEST_RELATIVE_GLOB = "products/*/*/tests.yaml"


def _manifest_mode(manifest_path: Path) -> str:
    """products/<product>/<mode>/tests.yaml -> <mode> (e.g. 'kubernetes')."""
    return manifest_path.parent.name


def load_test_manifests(docs_tests_root: Optional[Path]) -> List[Tuple[Path, str, Dict[str, Any]]]:
    """[(path, mode, parsed)] for every manifest in the docs-tests checkout."""
    if yaml is None or docs_tests_root is None:
        return []
    found = []
    for mpath in sorted(docs_tests_root.glob(MANIFEST_RELATIVE_GLOB)):
        try:
            data = yaml.safe_load(mpath.read_text(encoding="utf-8")) or {}
        except Exception as exc:
            raise RuntimeError(f"{mpath}: could not be parsed as YAML: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("scenarios"), dict):
            raise RuntimeError(f"{mpath}: no `scenarios:` mapping.")
        found.append((mpath, _manifest_mode(mpath), data))
    return found


def _resolve_manifest_ref(
    ref: Dict[str, Any],
    mode: str,
    version: str,
    reverse_index: Dict[str, Set[str]],
    manifest_path: Path,
    scenario: str,
    content_root: str = "content/docs",
) -> Optional[str]:
    """A manifest step -> the content path it means in THIS version root.

    Returns None when the ref names a page that does not exist in this root,
    which is normal: a guide added after a release is absent from the older
    tree, and that scenario simply does not apply there.
    """
    root_prefix = version_root(content_root, mode, version) + "/"
    if "page" in ref:
        return root_prefix + str(ref["page"]).lstrip("/")
    source = ref.get("source")
    if not source:
        raise RuntimeError(
            f"{manifest_path}: scenario '{scenario}' has a step with neither "
            f"`source:` nor `page:`."
        )
    key = f"assets/{str(source).lstrip('/')}"
    candidates = sorted(c for c in reverse_index.get(key, ()) if c.startswith(root_prefix))
    if not candidates:
        return None
    if len(candidates) > 1:
        # Ambiguity is a real authoring error, not something to guess at: two
        # pages in one version root reusing the same snippet means `source:`
        # cannot identify which one the scenario is about.
        raise RuntimeError(
            f"{manifest_path}: scenario '{scenario}' step source '{source}' resolves to "
            f"{len(candidates)} pages under {root_prefix}: {', '.join(candidates)}. "
            f"Name the page directly with `page:` instead."
        )
    return candidates[0]


def build_test_cases_from_manifests(
    repo_root: Path,
    docs_tests_root: Optional[Path],
    generated_dir: Path,
    filter_test_name: Optional[str] = None,
    versions: Optional[Sequence[str]] = None,
) -> Tuple[List[TestCase], Set[Tuple[str, str]], List[str]]:
    """Test cases declared in docs-tests manifests.

    Also returns the (page, scenario-name) pairs the manifests actually resolved,
    so the front-matter pass can skip exactly those and nothing else.

    Keyed by resolved PAGE rather than by (mode, name): a scenario name is not
    unique within a mode either. `llm-model-headers` is declared both on
    traffic-management/transformations/llm-model-headers.md and on
    llm/transformations.md, and `tracing` on both a transformations page and
    observability/traces/setup.md. Claiming by name alone silently dropped the
    other page's test.
    """
    manifests = load_test_manifests(docs_tests_root)
    if not manifests:
        return [], set(), []

    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from reuse_consumers import build_reverse_index
    except Exception as exc:
        raise RuntimeError(f"manifest discovery needs reuse_consumers.py: {exc}") from exc
    reverse_index = build_reverse_index(repo_root)

    test_cases: List[TestCase] = []
    claimed: Set[Tuple[str, str]] = set()
    tested_documents: List[str] = []

    for mpath, mode, data in manifests:
        # Consuming sites do not all lay content out the same way: one puts it at
        # content/docs/<mode>/<version>/, another at
        # content/<lang>/<product>/<mode>/<version>/. The manifest says which,
        # rather than this guessing from the tree.
        content_root = str(data.get("content_root") or "content/docs").strip("/")
        prerequisites = data.get("prerequisites") or {}
        for key, entry in (data.get("scenarios") or {}).items():
            if not isinstance(entry, dict):
                raise RuntimeError(f"{mpath}: scenario '{key}' is not a mapping.")
            # Scenario names are not unique within a mode (llm-model-headers is
            # declared on a traffic-management page and on an llm page), but a
            # manifest is a mapping. The key only has to be unique; `name:` is
            # the scenario's real name, which test selection and results use.
            name = str(entry.get("name") or key)
            if filter_test_name and filter_test_name != name and not filter_test_name.startswith(f"{name}::"):
                continue

            refs: List[Dict[str, Any]] = []
            for need in entry.get("needs") or []:
                if need not in prerequisites:
                    raise RuntimeError(
                        f"{mpath}: scenario '{name}' needs '{need}', which is not in `prerequisites:`."
                    )
                refs.append(prerequisites[need])
            refs.extend(entry.get("before") or [])
            own = {k: v for k, v in entry.items() if k in ("source", "page", "path", "assert")}
            if own:
                refs.append(own)
            if not refs:
                raise RuntimeError(f"{mpath}: scenario '{name}' has no steps.")

            runner = str(entry.get("runner") or "linux")
            if runner not in RUNNERS:
                raise RuntimeError(
                    f"{mpath}: scenario '{name}' has `runner: {runner}`; use one of {', '.join(RUNNERS)}."
                )

            check_output = bool(entry.get("check_output", False))
            shell = str(entry.get("shell") or "bash")
            if shell not in SHELLS:
                raise RuntimeError(
                    f"{mpath}: scenario '{name}' has `shell: {shell}`; use one of {', '.join(SHELLS)}."
                )

            raw_type = entry.get("type", "functional")
            test_types = raw_type if isinstance(raw_type, list) else [raw_type]
            test_types = [t for t in test_types if isinstance(t, str) and t]
            if not test_types:
                raise RuntimeError(f"{mpath}: scenario '{name}' has an empty `type:`.")
            unknown = [t for t in test_types if t not in TEST_TYPES]
            if unknown:
                raise RuntimeError(
                    f"{mpath}: scenario '{name}' has `type: {', '.join(unknown)}`; use {' or '.join(TEST_TYPES)}."
                )

            # A ref absent from one version root is normal (see below), but a
            # ref absent from EVERY tested root names a page that moved or was
            # deleted, and the scenario would silently stop running.
            ref_found = [False] * len(refs)
            any_root = False
            for version in tested_versions(data, repo_root, versions):
                if not (repo_root / version_root(content_root, mode, version)).is_dir():
                    continue
                any_root = True
                for i, ref in enumerate(refs):
                    if not ref_found[i]:
                        r = _resolve_manifest_ref(ref, mode, version, reverse_index, mpath, name, content_root)
                        ref_found[i] = r is not None and (repo_root / r).is_file()
                sources: List[Dict[str, Any]] = []
                incomplete = False
                for ref in refs:
                    resolved = _resolve_manifest_ref(
                        ref, mode, version, reverse_index, mpath, name, content_root
                    )
                    # Absent from this root (added after a release, or disabled
                    # by renaming to .txt): the scenario does not apply here.
                    if resolved is None or not (repo_root / resolved).is_file():
                        incomplete = True
                        break
                    src: Dict[str, Any] = {"file": resolved, "path": ref.get("path")}
                    if ref.get("assert"):
                        src["assert"] = list(ref["assert"])
                    sources.append(src)
                if incomplete or not sources:
                    continue

                document = repo_root / sources[-1]["file"]
                rel_doc = sources[-1]["file"]
                claimed.add((rel_doc, name))
                tested_documents.append(rel_doc)
                doc_slug = sanitize_name(str(Path(rel_doc).with_suffix("")))
                for test_type in test_types:
                    effective_name = name if len(test_types) == 1 else f"{name}::{test_type}"
                    if filter_test_name and filter_test_name not in (name, effective_name):
                        continue
                    test_slug = sanitize_name(effective_name)
                    test_cases.append(
                        TestCase(
                            document=document,
                            name=effective_name,
                            sources=sources,
                            script_path=generated_dir / f"{doc_slug}-{test_slug}{'.ps1' if shell == 'pwsh' else '.sh'}",
                            manifest_path=generated_dir / f"{doc_slug}-{test_slug}.manifest.json",
                            type=test_type,
                            runner=runner,
                            shell=shell,
                            check_output=check_output,
                        )
                    )

            if any_root:
                for ref, found in zip(refs, ref_found):
                    if not found:
                        _warn_stale_ref(mpath, docs_tests_root, f"scenario '{name}'", ref)

        # `skip:` names pages that deliberately have no test (a section index,
        # a concept page), the manifest form of front matter `test: skip`. They
        # count as covered, so coverage measures pages someone decided about.
        # `dir:` skips every page under a folder, for generated pages such as
        # a CLI reference, where new pages appear without anyone editing here.
        for ref in data.get("skip") or []:
            if not isinstance(ref, dict):
                raise RuntimeError(f"{mpath}: each `skip:` entry needs `page:`, `source:` or `dir:`.")
            found = any_root = False
            for version in tested_versions(data, repo_root, versions):
                if not (repo_root / version_root(content_root, mode, version)).is_dir():
                    continue
                any_root = True
                if "dir" in ref:
                    folder = repo_root / version_root(content_root, mode, version) / str(ref["dir"]).strip("/")
                    found = found or folder.is_dir()
                    tested_documents.extend(
                        p.relative_to(repo_root).as_posix() for p in folder.rglob("*.md")
                    )
                    continue
                resolved = _resolve_manifest_ref(ref, mode, version, reverse_index, mpath, "skip", content_root)
                if resolved and (repo_root / resolved).is_file():
                    found = True
                    tested_documents.append(resolved)
            if any_root and not found:
                _warn_stale_ref(mpath, docs_tests_root, "skip", ref)

    return test_cases, claimed, sorted(set(tested_documents))


_STALE_REFS_WARNED: Set[Tuple[str, str, str, str]] = set()


def _warn_stale_ref(manifest_path: Path, docs_tests_root: Optional[Path], where: str, ref: Dict[str, Any]) -> None:
    """Report a manifest ref that resolves in no tested version root.

    The runner drops such a scenario without failing, because a page missing
    from ONE root is normal (added after a release). Missing from all of them
    means the page moved or was deleted, so the test quietly stopped running
    while coverage still counted its new path as tested by something else.
    The `::warning` form shows up as an annotation on the workflow run.
    """
    try:
        shown = manifest_path.relative_to(docs_tests_root).as_posix() if docs_tests_root else str(manifest_path)
    except ValueError:
        shown = str(manifest_path)
    target = ref.get("page") or ref.get("source") or ref.get("dir")
    kind = "page" if "page" in ref else "source" if "source" in ref else "dir"
    # Discovery runs more than once per invocation; say it once.
    key = (shown, where, kind, str(target))
    if key in _STALE_REFS_WARNED:
        return
    _STALE_REFS_WARNED.add(key)
    print(
        f"::warning file={shown}::{where}: {kind} '{target}' exists in no tested version root, "
        f"so it never runs. Point it at the page's new path, or remove it.",
        file=sys.stderr,
    )


def build_test_cases(
    repo_root: Path,
    docs_glob: str,
    generated_dir: Path,
    docs_tests_root: Optional[Path] = None,
    versions: Optional[Sequence[str]] = None,
) -> Tuple[List[TestCase], List[str], Dict[str, int], int]:
    """`versions` widens discovery past TESTED_VERSIONS; see tested_versions()."""
    test_cases: List[TestCase] = []
    tested_documents: List[str] = []
    total_by_version: Dict[str, int] = {}
    total_documents = 0

    manifest_cases, claimed, manifest_docs = build_test_cases_from_manifests(
        repo_root, docs_tests_root, generated_dir, versions=versions
    )
    # Every manifest whose tree exists in this repo resolves, and one repo can
    # host several products (the docs hub has enterprise agentgateway AND
    # enterprise kgateway). The glob is what names this run's product, so keep
    # only the scenarios and pages under it. Otherwise the agentgateway run
    # would also run the kgateway scenarios, with the wrong license.
    in_glob = {p.relative_to(repo_root).as_posix() for p in repo_root.glob(docs_glob)}
    test_cases.extend(c for c in manifest_cases if c.document.relative_to(repo_root).as_posix() in in_glob)
    tested_documents.extend(d for d in manifest_docs if d in in_glob)

    roots = manifest_version_roots(repo_root, docs_tests_root, versions)
    for md_file in sorted(repo_root.glob(docs_glob)):
        rel = md_file.relative_to(repo_root).as_posix()
        vk = version_label(rel, roots)
        if not vk:
            if _version_segment(rel) not in (tuple(versions) if versions else TESTED_VERSIONS):
                continue
            vk = _version_key(rel)
        total_by_version[vk] = total_by_version.get(vk, 0) + 1
        total_documents += 1
        # Front matter `test:` is read only in the content/docs layout, as before.
        # The hub's content/en/ pages still carry a few old front-matter tests
        # that never ran; counting those pages must not start running them.
        if _version_segment(rel) not in (tuple(versions) if versions else TESTED_VERSIONS):
            continue
        cases, docs = build_test_cases_from_file(repo_root, md_file, generated_dir)
        # A manifest declaration wins over the front-matter copy of the SAME
        # scenario on the SAME page, so a converted area does not run twice
        # while its front matter is still present. Page-scoped because a
        # scenario name identifies nothing on its own: it repeats across modes
        # (csrf, extproc, direct-response) and across pages within one mode
        # (llm-model-headers, tracing).
        cases = [c for c in cases if (rel, c.name.split("::")[0]) not in claimed]
        test_cases.extend(cases)
        tested_documents.extend(docs)

    return test_cases, sorted(set(tested_documents)), total_by_version, total_documents


def generate_script_and_manifest(
    repo_root: Path,
    definition: Dict,
    script_path: Path,
    manifest_path: Path,
    docs_tests_root: Optional[Path] = None,
    upstream_root: Optional[Path] = None,
    upstream_version_for: Optional[Dict[str, str]] = None,
) -> Set[Path]:
    """Write the scenario's script and manifest; return every file it read."""
    if yaml is None:
        raise RuntimeError("PyYAML is required. Install it with: pip install pyyaml")

    extractor = Extractor(
        repo_root=repo_root,
        definition=definition,
        docs_tests_root=docs_tests_root,
        upstream_root=upstream_root,
        upstream_version_for=upstream_version_for,
    )
    extractor.walk()

    blocks = extractor.select_blocks()
    test_includes = extractor.select_test_includes()
    script = extractor.build_script(blocks, test_includes)
    manifest = extractor.build_manifest(blocks, test_includes)

    script_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    script_path.write_text(script, encoding="utf-8")
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    return extractor.read_files()


@dataclass
class UnattachedMarkup:
    page: Path            # absolute
    selectors: Set[str]
    kind: str
    reason: str


def load_annotation_reports(paths: List[str]) -> List[UnattachedMarkup]:
    """Read `annotations.py attach --report` files: the markup that did not attach.

    Such markup can make a scenario test less than it claims.
    """
    unattached: List[UnattachedMarkup] = []
    for path in paths:
        report = json.loads(Path(path).read_text(encoding="utf-8"))
        repo = Path(report["repo"])
        for row in report.get("changed", []):
            if row["state"] == "needs-update" and row["kind"] in ("tag", "hidden"):
                unattached.append(UnattachedMarkup(
                    (repo / row["page"]).resolve(),
                    {x.strip() for x in row["label"].split(",") if x.strip()},
                    row["kind"], row.get("reason", ""),
                ))
    return unattached


def unattached_for(test_case: "TestCase", read: Set[Path], unattached: List[UnattachedMarkup]) -> List[UnattachedMarkup]:
    """Markup the scenario would have selected, on a page it read, that did not attach."""
    selectors = {x.strip() for src in test_case.sources for x in str(src.get("path") or "").split(",") if x.strip()}
    return [u for u in unattached if u.page in read and u.selectors & selectors]


def write_job_summary(skipped: Dict[str, Dict[str, Any]]) -> None:
    """List skipped scenarios in the GitHub job summary, if there is one.

    The changed tested blocks themselves are listed once by
    `annotations.py attach --summary`; this runs once per scenario in a shard.
    """
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary or not skipped:
        return
    lines = [
        "| Skipped scenario (needs update) | What did not attach |", "| --- | --- |",
    ]
    for key, info in sorted(skipped.items()):
        what = "; ".join(f"{m['kind']} `{m['paths']}` on {m['page']}" for m in info["markup"])
        lines.append(f"| `{key}` | {what} |")
    with open(summary, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n\n")


# Environment variables whose values must never be logged or reach an artifact. CI
# passes API keys and license keys to the tests through the environment, and
# a page's `helm install --set ...apiKey=$OPENAI_API_KEY` stores the literal
# value in the release, so `helm get values` and pod specs repeat it. GitHub
# masks secrets in logs but not in uploaded artifacts, and the artifacts of a
# public repo can be downloaded by anyone signed in to GitHub.
SECRET_ENV_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|LICENSE|CREDENTIAL", re.IGNORECASE)
# Shorter values are too likely to match ordinary text ("true", a port number).
MIN_SECRET_LEN = 8
REDACTED = "<redacted>"


def secret_env_values(env: Optional[Dict[str, str]] = None) -> List[str]:
    """Values of secret-looking environment variables, longest first."""
    env = os.environ if env is None else env
    values = {v.strip() for k, v in env.items() if SECRET_ENV_NAME.search(k) and len(v.strip()) >= MIN_SECRET_LEN}
    return sorted(values, key=len, reverse=True)


def redact(text: str, values: Optional[List[str]] = None) -> str:
    """`text` with every secret environment value replaced by REDACTED."""
    if not text:
        return text
    for value in secret_env_values() if values is None else values:
        if value in text:
            text = text.replace(value, REDACTED)
    return text


class RedactingFilter(logging.Filter):
    """Redacts secret values from every log record, whatever logs it."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        clean = redact(message)
        if clean != message:
            record.msg, record.args = clean, None
        return True


def run_command(command: List[str], cwd: Path, env: Optional[Dict[str, str]] = None) -> Tuple[int, str]:
    logger.debug("$ %s", " ".join(command))

    proc = subprocess.Popen(
        command,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        # UTF-8 on every OS: Windows would otherwise decode with its locale
        # code page and fail on the check marks YAMLTest prints.
        encoding="utf-8",
        errors="replace",
        env={**os.environ, **env} if env else None,
    )

    output_lines: List[str] = []
    if proc.stdout is not None:
        secrets = secret_env_values({**os.environ, **env} if env else None)
        for line in proc.stdout:
            line = redact(line, secrets)
            output_lines.append(line)
            logger.debug("%s", line.rstrip())

    return_code = proc.wait()
    return return_code, "".join(output_lines)


def scrub_secrets(context_dir: Path, values: Optional[List[str]] = None) -> int:
    """Replace every secret value in the files under context_dir. Returns files changed."""
    values = secret_env_values() if values is None else values
    if not values or not context_dir.is_dir():
        return 0
    changed = 0
    for path in context_dir.rglob("*"):
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        scrubbed = redact(text, values)
        if scrubbed != text:
            path.write_text(scrubbed, encoding="utf-8")
            changed += 1
    return changed


def collect_cluster_context(cluster_name: str, context_dir: Path) -> None:
    """Collect Kubernetes diagnostics from a kind cluster into context_dir.

    Mirrors the procgen server-status action: gathers pod logs, failed pods,
    events, nodes, CRDs, services, deployments, and helm values for every
    namespace, saving everything under context_dir/<category>/.

    Uses the kubeconfig exported from kind directly to avoid --context flag
    ordering issues with kubectl plugins/multi-resource commands.
    """
    # Export the kubeconfig for this cluster into a temp env var so we never
    # need --context anywhere (avoids "flags cannot be placed before plugin name").
    kubeconfig_result = subprocess.run(
        ["kind", "get", "kubeconfig", "--name", cluster_name],
        capture_output=True, text=True, timeout=30,
    )
    kubeconfig_content = kubeconfig_result.stdout
    kubeconfig_env = {**os.environ, "KUBECONFIG": ""}

    # Write kubeconfig to a temp file so subprocesses can share it
    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as kf:
        kf.write(kubeconfig_content)
        kubeconfig_path = kf.name

    kubeconfig_env["KUBECONFIG"] = kubeconfig_path
    base_cmd = ["kubectl"]

    def run(args: List[str], out_file: Optional[Path] = None) -> str:
        cmd = base_cmd + args
        logger.debug("  $ %s", " ".join(cmd))
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=60, env=kubeconfig_env)
            output = result.stdout + result.stderr
        except Exception as exc:
            output = str(exc)
        if out_file:
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_text(output, encoding="utf-8")
        return output

    def run_raw(cmd: List[str], timeout: int = 30) -> subprocess.CompletedProcess:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=kubeconfig_env)

    try:
        logger.info("Collecting cluster context: %s -> %s", cluster_name, context_dir)
        context_dir.mkdir(parents=True, exist_ok=True)

        # Overview: pods, services, deployments across all namespaces (separate calls to avoid
        # the "flags before plugin name" error that comma-joined multi-resource gets can trigger)
        run(["get", "po", "-A"], context_dir / "pods.txt")
        run(["get", "svc", "-A"], context_dir / "services-overview.txt")
        run(["get", "deploy", "-A"], context_dir / "deployments-overview.txt")

        # Failed (non-Running) pods
        run(["get", "po", "-A", "--field-selector=status.phase!=Running", "-oyaml"],
            context_dir / "failed-pods.yaml")

        # Events sorted by time
        run(["get", "events", "-A", "--sort-by=.lastTimestamp"],
            context_dir / "events.txt")

        # Nodes
        nodes_dir = context_dir / "nodes"
        run(["get", "nodes", "-oyaml"], nodes_dir / "nodes.yaml")
        run(["describe", "nodes"], nodes_dir / "nodes-describe.log")

        # All custom resources — collect every CRD unconditionally
        crds_dir = context_dir / "crds"
        crd_list_output = run(["get", "crd", "--no-headers"])
        for line in crd_list_output.splitlines():
            parts = line.split()
            crd = parts[0] if parts else ""
            if not crd:
                continue
            run(["get", crd, "-A", "-oyaml"], crds_dir / f"{crd}.yaml")

        # Per-namespace pod logs, services, deployments, helm values
        ns_output = run_raw(
            base_cmd + ["get", "ns", "-o", "jsonpath={range .items[*]}{.metadata.name}{'\\n'}{end}"],
        )
        namespaces = [ns for ns in ns_output.stdout.splitlines() if ns.strip()]

        pods_dir = context_dir / "pods"
        svcs_dir = context_dir / "services"
        deploys_dir = context_dir / "deployments"
        helm_dir = context_dir / "helm-values"

        for ns in namespaces:
            # Pods
            pod_output = run_raw(
                base_cmd + ["-n", ns, "get", "po", "-o",
                            "jsonpath={range .items[*]}{.metadata.name}{'\\n'}{end}"],
            )
            for po in pod_output.stdout.splitlines():
                po = po.strip()
                if not po:
                    continue
                run(["-n", ns, "describe", "po", po], pods_dir / f"{ns}-{po}-describe.log")
                run(["-n", ns, "get", "po", po, "-oyaml"], pods_dir / f"{ns}-{po}-pod.yaml")
                # Container logs (previous then current)
                containers_out = run_raw(
                    base_cmd + ["-n", ns, "get", "po", po, "-o",
                                "jsonpath={range .spec.containers[*]}{.name}{'\\n'}{end}"],
                )
                for container in containers_out.stdout.splitlines():
                    container = container.strip()
                    if not container:
                        continue
                    prev = run_raw(base_cmd + ["-n", ns, "logs", "-p", "-c", container, po], timeout=60)
                    if prev.returncode == 0 and prev.stdout.strip():
                        log_text = prev.stdout
                    else:
                        curr = run_raw(base_cmd + ["-n", ns, "logs", "-c", container, po], timeout=60)
                        log_text = curr.stdout + curr.stderr
                    log_file = pods_dir / f"{ns}-{po}-{container}-logs.log"
                    log_file.parent.mkdir(parents=True, exist_ok=True)
                    log_file.write_text(log_text, encoding="utf-8")

            # Services
            svc_output = run_raw(
                base_cmd + ["-n", ns, "get", "svc", "-o",
                            "jsonpath={range .items[*]}{.metadata.name}{'\\n'}{end}"],
            )
            for svc in svc_output.stdout.splitlines():
                svc = svc.strip()
                if not svc:
                    continue
                run(["-n", ns, "describe", "svc", svc], svcs_dir / f"{ns}-{svc}-describe.log")
                run(["-n", ns, "get", "svc", svc, "-oyaml"], svcs_dir / f"{ns}-{svc}-svc.yaml")

            # Deployments
            deploy_output = run_raw(
                base_cmd + ["-n", ns, "get", "deploy", "-o",
                            "jsonpath={range .items[*]}{.metadata.name}{'\\n'}{end}"],
            )
            for deploy in deploy_output.stdout.splitlines():
                deploy = deploy.strip()
                if not deploy:
                    continue
                run(["-n", ns, "describe", "deploy", deploy], deploys_dir / f"{ns}-{deploy}-describe.log")
                run(["-n", ns, "get", "deploy", deploy, "-oyaml"], deploys_dir / f"{ns}-{deploy}-deploy.yaml")

            # Helm values
            helm_output = subprocess.run(
                ["helm", "list", "-n", ns, "-q"],
                capture_output=True, text=True, timeout=30, env=kubeconfig_env,
            )
            for chart in helm_output.stdout.splitlines():
                chart = chart.strip()
                if not chart:
                    continue
                helm_vals = subprocess.run(
                    ["helm", "get", "values", "-n", ns, chart, "-o", "yaml"],
                    capture_output=True, text=True, timeout=30, env=kubeconfig_env,
                )
                out_file = helm_dir / f"{ns}-{chart}.yaml"
                out_file.parent.mkdir(parents=True, exist_ok=True)
                out_file.write_text(helm_vals.stdout + helm_vals.stderr, encoding="utf-8")

        logger.info("Context collection complete: %s", context_dir)
    finally:
        os.unlink(kubeconfig_path)
        # Also on a partial collection: whatever was written is uploaded.
        scrubbed = scrub_secrets(context_dir)
        if scrubbed:
            logger.info("Redacted secret values in %d context file(s)", scrubbed)


# Number of times to retry "kind create cluster" when it fails pulling the node
# image from Docker Hub. These are transient registry timeouts/rate-limits, not
# test failures, so a short retry avoids spurious red runs (see nightly run flakes
# where 13 unrelated tests all died on "failed to pull image kindest/node").
CLUSTER_CREATE_ATTEMPTS = 3
CLUSTER_CREATE_RETRY_DELAY_SECONDS = 15

# Number of times to try "kind delete cluster" after a test, and the pause
# between tries. See the cleanup in run_test_case.
CLUSTER_DELETE_ATTEMPTS = 3
CLUSTER_DELETE_RETRY_DELAY_SECONDS = 5

# Substrings that mark a cluster-creation failure as a transient image-pull issue
# rather than a real problem with the test or cluster config. Matching is
# case-insensitive. We deliberately keep this narrow so genuine failures fail fast.
_TRANSIENT_PULL_MARKERS = (
    "failed to pull image",
    "registry-1.docker.io",
    "context deadline exceeded",
    "request canceled while waiting for connection",
    "i/o timeout",
    "tls handshake timeout",
)


def _is_transient_pull_failure(output: str) -> bool:
    lowered = output.lower()
    return any(marker in lowered for marker in _TRANSIENT_PULL_MARKERS)


def create_cluster_with_retries(cluster_name: str, repo_root: Path) -> Tuple[int, str]:
    """Create a kind cluster, retrying only on transient Docker Hub image-pull failures.

    The first successful pull seeds the local Docker image cache, so later clusters
    in the same job reuse it. A failed attempt may leave a partial cluster behind,
    so we delete by name before retrying. Returns the last (code, output) pair.
    """
    create_code, create_output = 0, ""
    for attempt in range(1, CLUSTER_CREATE_ATTEMPTS + 1):
        create_code, create_output = run_command(["kind", "create", "cluster", "--name", cluster_name], repo_root)
        if create_code == 0:
            return create_code, create_output
        if attempt == CLUSTER_CREATE_ATTEMPTS or not _is_transient_pull_failure(create_output):
            break
        logger.warning(
            "Transient image-pull failure creating cluster '%s' (attempt %d/%d); retrying in %ds",
            cluster_name, attempt, CLUSTER_CREATE_ATTEMPTS, CLUSTER_CREATE_RETRY_DELAY_SECONDS,
        )
        # Clean up any partial cluster so the retry starts from a clean slate.
        run_command(["kind", "delete", "cluster", "--name", cluster_name], repo_root)
        time.sleep(CLUSTER_CREATE_RETRY_DELAY_SECONDS)
    return create_code, create_output


# Number of times to run a test whose failure was a crash inside a tool, not a
# failing step. Helm 4's `--wait` can panic with "send on closed channel" in its
# kstatus watcher, a race in Helm itself (agentgateway/website run 42271149023:
# `helm upgrade -i agentgateway ... --wait` from quickstart/install.md died while
# the same step passed in every other test). The crash can leave the release in
# `pending-install`, so retrying only the helm command would hit "another
# operation is in progress". The whole test reruns instead, on a new cluster.
TOOL_CRASH_ATTEMPTS = 2

# Substrings that mark a failure as a tool crash. Matching is case-sensitive and
# deliberately narrow: a bare "panic:" would also catch a crashing agentgateway
# pod whose logs a test prints, and that is a real failure.
_TOOL_CRASH_MARKERS = (
    "panic: send on closed channel",
)


def _failure_text(result: Dict[str, Any]) -> str:
    """The error, the failed step's output, and any image pull errors from the
    cluster's events, where a failure's cause is written."""
    fs = result.get("failed_step") or {}
    return (
        f"{result.get('error') or ''}\n{fs.get('output_tail') or ''}\n"
        f"{result.get('image_pull_errors') or ''}"
    )


def image_pull_errors(cluster_name: str) -> str:
    """The cluster's "Failed to pull image" event messages, one per line.

    A registry that fails for a moment leaves the pod in ImagePullBackOff, and
    the test fails later on a wait that times out, with no sign of the cause in
    its own output (kgateway.dev run 47053927994: cr.kgateway.dev answered 522
    for over two minutes). Best effort: any error here returns "".
    """
    try:
        proc = subprocess.run(
            ["kubectl", "--context", f"kind-{cluster_name}", "get", "events", "-A",
             "--field-selector", "reason=Failed",
             "-o", "jsonpath={range .items[*]}{.message}{'\\n'}{end}"],
            capture_output=True, text=True, timeout=30,
        )
    except Exception:
        return ""
    lines = [line for line in proc.stdout.splitlines() if line.startswith("Failed to pull image")]
    return "\n".join(dict.fromkeys(lines))


def _is_tool_crash(result: Dict[str, Any]) -> bool:
    if result.get("status") == "passed":
        return False
    return any(marker in _failure_text(result) for marker in _TOOL_CRASH_MARKERS)


# Number of times to run a test whose failure was a download that the server
# refused for a moment, and the pause before each rerun. In agentgateway/website
# run 46587542115, github.com answered 45 release downloads (the Gateway API
# CRDs, `kubectl apply -f https://github.com/...`) with status 618 over nine
# minutes, and downloads in between succeeded, so 9 tests failed before
# reaching their own pages. The pause gives the server time to recover.
TRANSIENT_DOWNLOAD_ATTEMPTS = 3
TRANSIENT_DOWNLOAD_RETRY_DELAY_SECONDS = 30

# kubectl: `error: unable to read URL "https://...", server reported 618 , status code=618`.
# curl -f: `curl: (22) The requested URL returned error: 503`.
# helm (chart URL): `Error: failed to fetch https://.../tempo-1.24.4.tgz : 618 jwt:expired`
# (kgateway.dev run 46594315711, otel-stack).
# Only a status that means "try again later": 429, 5xx, and GitHub's 618. A 404
# is a wrong URL on the page, which a rerun cannot fix, so it is not matched.
#
# Go clients (helm, kubectl) that lose the connection get no status at all:
# `Error: failed to perform "FetchReference" on source: Get "https://cr.kgateway.dev/v2/...":
# read tcp 10.1.1.16:47170->172.67.165.197:443: read: connection reset by peer`
# (kgateway.dev run 46859884768, keycloak-setup). That form is matched only for
# an https URL whose host is a name, not an IP address: the tests' own requests
# go to the gateway's IP address, and a gateway that resets connections is a
# real failure.
#
# containerd (an image pull, from the cluster's events; see image_pull_errors):
# `Failed to pull image "cr.kgateway.dev/kgateway-dev/kgateway:v2.6.0-main": ...
# unexpected status from HEAD request to https://cr.kgateway.dev/v2/...: 522 <none>`
# (kgateway.dev run 47053927994, per-try-timeout).
_TRANSIENT_DOWNLOAD_RE = re.compile(
    r'Failed to pull image "[^"]+":[^\n]*?unexpected status from (?:GET|HEAD) request to '
    r"https://\S+?: (?:429|5\d\d)\b"
    r"|"
    r'unable to read URL "https?://[^"]+",.*?status code=(?:429|5\d\d|618)\b'
    r"|curl: \(22\) The requested URL returned error: (?:429|5\d\d|618)\b"
    r"|failed to fetch https?://\S+ : (?:429|5\d\d|618)\b"
    r'|Get "https://[A-Za-z][^"/:]*\.[A-Za-z]+[/:"][^"]*":[^\n]*?'
    r"(?:connection reset by peer|i/o timeout|TLS handshake timeout)"
)


def _is_transient_download_failure(result: Dict[str, Any]) -> bool:
    if result.get("status") == "passed":
        return False
    return bool(_TRANSIENT_DOWNLOAD_RE.search(_failure_text(result)))


def run_with_tool_crash_retry(
    run_once: Callable[[], Dict[str, Any]],
    key: str,
    sleep: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Run a test, and run it again if it failed on a known tool crash or a
    download that the server refused for a moment.

    `run_once` must start from a clean slate each call; run_test_case creates and
    deletes its own cluster, so it does. A result that needed a retry carries
    `retried: <count>` so a cause that keeps recurring still shows in the report.
    """
    result: Dict[str, Any] = {}
    attempt = 0
    while True:
        attempt += 1
        result = run_once()
        if _is_tool_crash(result) and attempt < TOOL_CRASH_ATTEMPTS:
            logger.warning(
                "Tool crash in %s (attempt %d/%d); rerunning the test",
                key, attempt, TOOL_CRASH_ATTEMPTS,
            )
            continue
        if _is_transient_download_failure(result) and attempt < TRANSIENT_DOWNLOAD_ATTEMPTS:
            logger.warning(
                "Download refused for a moment in %s (attempt %d/%d); rerunning the test in %ds",
                key, attempt, TRANSIENT_DOWNLOAD_ATTEMPTS, TRANSIENT_DOWNLOAD_RETRY_DELAY_SECONDS,
            )
            sleep(TRANSIENT_DOWNLOAD_RETRY_DELAY_SECONDS)
            continue
        break
    if attempt > 1:
        result["retried"] = attempt - 1
    return result


PORT_FORWARD_RE = re.compile(r"\bkubectl\s+port-forward\b")


def contains_port_forward(script_content: str) -> bool:
    """Report whether the script would actually run `kubectl port-forward`.

    Comment-only lines are ignored. A hidden `{{< doc-test >}}` block often
    documents *why* a test avoids port-forwarding, and naming the command in that
    comment used to reject the test even though nothing ran it. A line whose first
    non-whitespace character is `#` is never executed by bash, so skipping those
    cannot hide a real invocation. Trailing comments are deliberately left in
    scope: telling a real `#` from one inside a quoted string or heredoc needs a
    shell parser, and over-reporting is the safe direction here.
    """
    for line in script_content.splitlines():
        if line.lstrip().startswith("#"):
            continue
        if PORT_FORWARD_RE.search(line):
            return True
    return False


# kind names the control-plane container "<cluster>-control-plane" and that
# becomes the Kubernetes Node name, which must be a single DNS label: 63 chars.
# Over that, kubeadm init fails well before any doc content runs, with
# "[-]poststarthook/rbac/bootstrap-roles failed" and a livez timeout rather than
# anything naming the real problem.
#
# The old flat [:50] truncation had 7 chars of headroom and lost it when a
# scenario declaring more than one `type:` started producing `name::type` test
# names: "per-try-timeout-in-gatewaylistener::functional" lands on exactly 64.
# The budget is derived here instead of hardcoded, and a truncated name keeps a
# hash of the full one so two long scenarios sharing a prefix cannot collide.
KIND_NODE_SUFFIX = "-control-plane"
MAX_DNS_LABEL = 63
MAX_CLUSTER_NAME = MAX_DNS_LABEL - len(KIND_NODE_SUFFIX)


def make_cluster_name(prefix: str, test_slug: str) -> str:
    """A kind cluster name whose control-plane node name stays a valid DNS label."""
    name = f"{prefix}-{test_slug}"
    if len(name) <= MAX_CLUSTER_NAME:
        return name
    digest = hashlib.sha1(name.encode()).hexdigest()[:8]
    return f"{name[:MAX_CLUSTER_NAME - 9]}-{digest}"


# How much of a failed step to keep in the result: enough to show what ran and
# how it failed, without copying the whole script output a second time.
FAILED_STEP_COMMAND_LINES = 15
FAILED_STEP_OUTPUT_LINES = 30


STEP_MARKER_LINE = re.compile(r"^printf '%s\\n' '([^']+)' > ")


def step_hash(kind: str, file: str, command: str) -> str:
    """A short id for a step: its kind, page, and command, not its line, which moves as pages change.

    classify_pr_results.py computes the same id from a recorded failed_step,
    so the two must stay in step.
    """
    return hashlib.sha1(f"{kind}\0{file}\0{command.strip()}".encode()).hexdigest()[:12]


def script_steps(script: str) -> List[Tuple[str, str]]:
    """Every step marker in the script, in run order, with the command under it.

    The command is cut to FAILED_STEP_COMMAND_LINES lines, as failed_step
    records it, so step_hash gives the same id either way.
    """
    steps: List[Tuple[str, str]] = []
    lines = script.splitlines()
    for i, text in enumerate(lines):
        match = STEP_MARKER_LINE.match(text)
        if not match:
            continue
        command: List[str] = []
        for body in lines[i + 1:]:
            if body.startswith(("# Source:", "# Hidden source", "# Test include:")) or STEP_MARKER_LINE.match(body):
                break
            # The check_output wrapper (doc_test_capture_*, doc_test_expect_status)
            # is not the page's command: leave it out of what the author sees
            # and out of the step id.
            if body.startswith("doc_test_"):
                continue
            command.append(body)
        while command and not command[-1].strip():
            command.pop()
        steps.append((match.group(1), "\n".join(command[:FAILED_STEP_COMMAND_LINES])))
    return steps


ORIGIN_RE = re.compile(r"\sorigin=(\S+)\s*$")


def step_origin(script: str, marker: str) -> Optional[str]:
    """The file and line an author edits for a step, from the `origin=` on its source comment.

    `file` and `line` in a failed step name the page as reuse expands it, which
    test selection and failure matching rely on. `origin` is for people.
    """
    lines = script.splitlines()
    for i, text in enumerate(lines):
        m = STEP_MARKER_LINE.match(text)
        if m and m.group(1) == marker and i > 0:
            o = ORIGIN_RE.search(lines[i - 1])
            return o.group(1) if o and lines[i - 1].startswith("#") else None
    return None


def _parse_marker(marker: str) -> Optional[Tuple[str, str, int]]:
    kind, _, where = marker.strip().partition(" ")
    file, _, line = where.rpartition(":")
    if kind not in ("page", "setup", "assert") or not file or not line.isdigit():
        return None
    return kind, file, int(line)


def failed_step_from(marker: str, script: str, output: str) -> Optional[Dict[str, Any]]:
    """The step a failed script stopped on, from the last marker it wrote.

    `kind` is `page`, `setup`, or `assert` (see `step_marker` in
    doc_test_extract.py). That is what lets a pull request tell "your change
    broke a step" apart from "a test no longer matches the page". Returns None when the script wrote no
    marker, so it failed before its first step.

    `reached` lists the step_hash of every step that ran and finished before
    this one. A pull request's failure at a step the nightly run on main never
    got past says nothing about the PR, because that step may be broken on
    main too; classify_pr_results.py reads this to tell the two apart.
    """
    marker = marker.strip()
    parsed = _parse_marker(marker)
    if parsed is None:
        return None
    kind, file, line = parsed
    command = ""
    reached: List[str] = []
    for step_marker, step_command in script_steps(script):
        if step_marker == marker:
            command = step_command
            break
        step = _parse_marker(step_marker)
        if step is not None:
            reached.append(step_hash(step[0], step[1], step_command))
    origin = step_origin(script, marker)
    return {
        "kind": kind,
        "file": file,
        "line": line,
        **({"origin": origin} if origin else {}),
        "command": command,
        "output_tail": "\n".join(output.strip().splitlines()[-FAILED_STEP_OUTPUT_LINES:]),
        "reached": reached,
    }


def run_test_case_without_cluster(
    repo_root: Path, test_case: TestCase, script_content: str, context_slug: str, context_base_dir: Optional[Path]
) -> Dict:
    """Run a non-Linux scenario's script directly, with no kind cluster.

    DOC_TEST_BASH names the bash to use. On Windows, set it to Git Bash: a bare
    `bash` can resolve to the WSL launcher in System32 first.
    """
    step_file = test_case.script_path.with_suffix(".step")
    step_file.unlink(missing_ok=True)
    test_code, output = run_command(
        script_command(test_case), repo_root,
        env={"DOC_TEST_STEP_FILE": str(step_file)},
    )
    result: Dict[str, Any] = {
        "status": "passed" if test_code == 0 else "failed",
        "checks": [line.strip() for line in output.splitlines() if line.strip().startswith("✓ ")],
        "runner": test_case.runner,
    }
    if test_code != 0:
        result["error"] = output.strip()
        marker = step_file.read_text(encoding="utf-8") if step_file.exists() else ""
        failed_step = failed_step_from(marker, script_content, output)
        if failed_step:
            result["failed_step"] = failed_step
        if context_base_dir is not None:
            context_dir = context_base_dir / context_slug
            context_dir.mkdir(parents=True, exist_ok=True)
            (context_dir / "test-execution.log").write_text(output, encoding="utf-8")
            scrub_secrets(context_dir)
            result["context_dir"] = str(context_dir.relative_to(repo_root))
    return result


def run_test_case(repo_root: Path, test_case: TestCase, cluster_prefix: str, context_base_dir: Optional[Path] = None, pause: bool = False, keep_cluster: bool = False) -> Dict:
    test_slug = sanitize_name(test_case.name)
    cluster_name = make_cluster_name(cluster_prefix, test_slug)

    # Build a unique context dir slug from the full report key (doc_rel::test_name),
    # e.g. content/docs/kubernetes/main/security/csrf.md::default  ->
    #      content-docs-kubernetes-main-security-csrf--default
    # This avoids collisions when the same test name appears in multiple doc versions.
    doc_rel = test_case.document.relative_to(repo_root).as_posix()
    context_slug = sanitize_name(f"{doc_rel.removesuffix('.md')}--{test_case.name}")

    checks: List[str] = []
    status = "failed"
    error: Optional[str] = None
    failed_step: Optional[Dict[str, Any]] = None
    cleanup_warning: Optional[str] = None
    collected_context_dir: Optional[Path] = None
    pull_errors = ""

    logger.info('\n')
    logger.info("=== Running test: %s (%s) ===", test_case.name, doc_rel)

    script_content = test_case.script_path.read_text(encoding="utf-8")
    if contains_port_forward(script_content):
        logger.warning("SKIPPED (port-forward): %s", doc_rel)
        return {
            "status": "failed",
            "checks": checks,
            "error": "Test shell script contains 'kubectl port-forward', which is not supported in automated tests.",
        }

    if test_case.runner != "linux":
        return run_test_case_without_cluster(repo_root, test_case, script_content, context_slug, context_base_dir)

    create_code, create_output = create_cluster_with_retries(cluster_name, repo_root)
    if create_code != 0:
        # Best-effort context collection even if cluster creation partially failed
        if context_base_dir is not None:
            collected_context_dir = context_base_dir / context_slug
            collected_context_dir.mkdir(parents=True, exist_ok=True)
            (collected_context_dir / "test-execution.log").write_text(create_output, encoding="utf-8")
            try:
                collect_cluster_context(cluster_name, collected_context_dir)
            except Exception as exc:
                logger.warning("Context collection skipped: %s", exc)
        return {
            "status": "failed",
            "checks": checks,
            "error": create_output.strip(),
            "cluster": cluster_name,
            **({"context_dir": str(collected_context_dir.relative_to(repo_root))} if collected_context_dir else {}),
        }

    verbose = logger.isEnabledFor(logging.DEBUG)
    already_running = subprocess.run(["pgrep", "-x", "cloud-provider-kind"], capture_output=True).returncode == 0
    if already_running:
        logger.info("cloud-provider-kind already running, skipping start")
        cloud_provider = None
    else:
        cloud_provider = subprocess.Popen(
            ["cloud-provider-kind", "--gateway-channel", "disabled"],
            cwd=str(repo_root),
            stdout=None,
            stderr=None if verbose else subprocess.DEVNULL,
            text=True,
        )

    try:
        time.sleep(2)
        step_file = test_case.script_path.with_suffix(".step")
        step_file.unlink(missing_ok=True)
        test_code, output = run_command(
            script_command(test_case), repo_root,
            env={"DOC_TEST_STEP_FILE": str(step_file)},
        )
        checks = [line.strip() for line in output.splitlines() if line.strip().startswith("✓ ")]
        status = "passed" if test_code == 0 else "failed"
        if test_code != 0:
            error = output.strip()
            marker = step_file.read_text(encoding="utf-8") if step_file.exists() else ""
            failed_step = failed_step_from(marker, script_content, output)
            # Read before the cluster is deleted: a registry error shows only
            # in the pod events, not in the test output.
            pull_errors = image_pull_errors(cluster_name)
            # Collect cluster diagnostics before the cluster is deleted
            if context_base_dir is not None:
                collected_context_dir = context_base_dir / context_slug
                collected_context_dir.mkdir(parents=True, exist_ok=True)
                (collected_context_dir / "test-execution.log").write_text(output, encoding="utf-8")
                try:
                    collect_cluster_context(cluster_name, collected_context_dir)
                except Exception as exc:
                    logger.warning("Context collection error: %s", exc)
    finally:
        if keep_cluster:
            # Leave the cluster up for an external capture step (e.g. port-forward + Playwright).
            # cloud-provider-kind is still stopped: the pods are up and port-forward to the proxy
            # deployment works without it, and leaving the daemon running would leak a process.
            if cloud_provider is not None:
                cloud_provider.terminate()
                try:
                    cloud_provider.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    cloud_provider.kill()
            logger.info(
                "--keep-cluster set: cluster '%s' left running (kubeconfig context 'kind-%s'). "
                "Clean up with: kind delete cluster --name %s",
                cluster_name, cluster_name, cluster_name,
            )
        else:
            if pause:
                logger.info("--pause set: cluster '%s' is kept running. Press Ctrl+C to clean up and exit.", cluster_name)
                try:
                    while True:
                        time.sleep(1)
                except KeyboardInterrupt:
                    logger.info("Interrupted — deleting cluster '%s'...", cluster_name)

            if cloud_provider is not None:
                cloud_provider.terminate()
                try:
                    cloud_provider.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    cloud_provider.kill()

            # Deleting the cluster is cleanup, not part of the test. Docker can
            # fail to stop the node container for a moment ("did not receive an
            # exit event", agentgateway/website run 46587542115, where a passing
            # helm-install was reported failed for it), so try again, and if it
            # still fails, warn instead of failing the test.
            for delete_attempt in range(1, CLUSTER_DELETE_ATTEMPTS + 1):
                delete_code, delete_output = run_command(["kind", "delete", "cluster", "--name", cluster_name], repo_root)
                if delete_code == 0:
                    break
                if delete_attempt < CLUSTER_DELETE_ATTEMPTS:
                    time.sleep(CLUSTER_DELETE_RETRY_DELAY_SECONDS)
            if delete_code != 0:
                logger.warning("Could not delete cluster '%s': %s", cluster_name, delete_output.strip())
                cleanup_warning = delete_output.strip()

    result = {
        "status": status,
        "checks": checks,
        "cluster": cluster_name,
    }
    if error:
        result["error"] = error
    if failed_step:
        result["failed_step"] = failed_step
    if pull_errors:
        result["image_pull_errors"] = pull_errors
    if cleanup_warning:
        result["cleanup_warning"] = cleanup_warning
    if collected_context_dir is not None:
        result["context_dir"] = str(collected_context_dir.relative_to(repo_root))
    return result


def write_report(
    report_path: Path,
    tested_documents: List[str],
    test_results: Dict[str, Dict],
    total_documents: int = 0,
    total_by_version: Optional[Dict[str, int]] = None,
    skipped: Optional[Dict[str, Dict[str, Any]]] = None,
    version_roots: Optional[Dict[str, str]] = None,
) -> None:
    if yaml is None:
        raise RuntimeError("PyYAML is required. Install it with: pip install pyyaml")

    report = {
        "tested_documents": tested_documents,
        "total_documents": total_documents,
        "total_documents_by_version": total_by_version or {},
        "tests": test_results,
    }
    # report_summary.py groups tested_documents by these labels, so its
    # per-version rows match total_documents_by_version.
    if version_roots:
        report["version_roots"] = version_roots
    # Kept out of `tests`: everything that reads `tests` counts any status
    # other than passed as a failure, and a skip here is a warning.
    if skipped:
        report["skipped_needs_update"] = skipped
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(redact(yaml.safe_dump(report, sort_keys=False)), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate and run doc tests from page YAML front matter metadata.")
    parser.add_argument("--repo-root", default=".", help="Workspace root")
    parser.add_argument(
        "--docs-tests-root",
        default=None,
        help="Path to a docs-tests checkout, for {{< doc-test file=\"...\" >}} external "
        "content and scenario manifests. Defaults to $DOCS_TESTS_ROOT, else the docs-tests "
        "checkout this script runs from.",
    )
    parser.add_argument(
        "--upstream-root",
        default=None,
        help="Path to a checkout of the repo this site rebases its content from. Only "
        "needed for a site whose pages are {{< rebase >}} shells: without it such a "
        "page extracts to nothing, because the shell is all there is on disk. Can also "
        "be set via the UPSTREAM_ROOT environment variable.",
    )
    parser.add_argument(
        "--upstream-versions",
        default=None,
        help="JSON object mapping this site's versions to the upstream version root "
        "that feeds each, e.g. '{\"latest\": \"latest\"}'. A version left out is "
        "skipped rather than guessed, which is how versions fed by a frozen upstream "
        "tree stay out. Can also be set via UPSTREAM_VERSIONS.",
    )
    parser.add_argument("--docs-glob", default="content/docs/**/*.md", help="Glob to discover markdown docs")
    parser.add_argument("--version", default="2.2.x", help="Default context.version")
    parser.add_argument("--product", default="kubernetes", help="Default context.product")
    parser.add_argument(
        "--condition",
        action="append",
        default=[],
        metavar="NAME",
        help="Also match {{< conditional-text include-if/exclude-if >}} gates that name NAME, "
        "besides the product (e.g. agentgateway, for a site whose gates name the product). "
        "Repeatable.",
    )
    parser.add_argument(
        "--generated-dir",
        default="out/tests/generated",
        help="Directory where generated scripts/manifests are written",
    )
    parser.add_argument(
        "--report-file",
        default="out/tests/generated/test-results.yaml",
        help="YAML report file path",
    )
    parser.add_argument("--cluster-prefix", default="doc-test", help="Kind cluster name prefix")
    parser.add_argument(
        "--types",
        default=None,
        metavar="LIST",
        help="Comma-separated test types to run, e.g. 'functional'. Default: all types. "
        "'schema' = config-vs-schema comparison, no execution. 'functional' = real behavior "
        "in a real cluster, with in-cluster stand-ins for external services (the default for "
        "any scenario that doesn't declare a type).",
    )
    parser.add_argument(
        "--verbose",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Stream all command output (default: enabled)",
    )
    parser.add_argument("--generate-only", action="store_true", help="Only generate scripts/manifests, do not run tests")
    parser.add_argument("--list-tests", action="store_true", help="Print discovered test cases as JSON to stdout and exit")
    parser.add_argument("--file", nargs="+", default=None, metavar="FILE", help="Path(s) to one or more markdown files to test (relative to repo root or absolute)")
    parser.add_argument("--test", default=None, help="Name of a specific test scenario to run (only used when --file specifies a single file)")
    parser.add_argument("--pause", action="store_true", help="After the test, keep the cluster running until Ctrl+C, then clean up")
    parser.add_argument(
        "--keep-cluster",
        action="store_true",
        help="After the test, leave the kind cluster running and exit (non-blocking) instead of deleting it. "
        "Use for screenshot capture: an external step can port-forward the proxy and run Playwright against "
        "the kept cluster (kubeconfig context 'kind-<cluster>'), then run 'kind delete cluster --name <cluster>'.",
    )
    parser.add_argument(
        "--keep-cluster-file",
        default=None,
        metavar="PATH",
        help="With --keep-cluster, write the kept cluster name(s) to PATH (one per line) so CI can port-forward and later delete them.",
    )
    parser.add_argument(
        "--annotation-report",
        action="append",
        default=[],
        metavar="PATH",
        help="Report from `annotations.py attach --report` (repeatable, one per attached checkout). "
             "A scenario that would select markup which did not attach is skipped with a warning, "
             "not run with steps missing.",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
        stream=sys.stderr,
    )
    for handler in logging.getLogger().handlers:
        handler.addFilter(RedactingFilter())

    repo_root = Path(args.repo_root).resolve()
    generated_dir = (repo_root / args.generated_dir).resolve()
    report_path = (repo_root / args.report_file).resolve()
    docs_tests_root = resolve_docs_tests_root(args.docs_tests_root)

    upstream_root_value = args.upstream_root or os.environ.get("UPSTREAM_ROOT")
    upstream_root = Path(upstream_root_value).resolve() if upstream_root_value else None
    upstream_versions_value = args.upstream_versions or os.environ.get("UPSTREAM_VERSIONS")
    upstream_version_for: Dict[str, str] = {}
    if upstream_versions_value:
        try:
            upstream_version_for = json.loads(upstream_versions_value)
        except json.JSONDecodeError as exc:
            logger.error("--upstream-versions is not valid JSON: %s", exc)
            return 1
    if upstream_root and not upstream_version_for:
        # Fail rather than expand nothing: a rebase shell with no version map
        # extracts to an empty script that passes, which is the failure mode this
        # whole framework exists to avoid.
        logger.error("--upstream-root was given without --upstream-versions; a rebase "
                     "shell cannot be resolved without knowing which upstream version "
                     "feeds each of this site's versions.")
        return 1

    if args.file:
        filter_test_name = args.test if len(args.file) == 1 else None
        # Naming ONE file is a deliberate act (someone debugging a specific
        # guide), so it is always honoured. A bulk list is CI passing its
        # changed files, and there the untested trees have to be filtered out to
        # match build_test_cases(); see tested_versions().
        skip_untested = len(args.file) > 1
        tree_roots = manifest_tree_roots(repo_root, docs_tests_root)
        test_cases = []
        tested_docs: List[str] = []
        skipped_trees: Dict[str, int] = {}
        # A named file's scenarios can live in a manifest instead of its front
        # matter, and once an area is converted its front matter is stripped.
        # Reading front matter alone here made a PR's changed-file selection log
        # "No test metadata" and drop those tests, and made the per-test run
        # (`--file X --test Y`) fail with "No test named" for a test that
        # full discovery had just listed. Same page-scoped precedence as
        # build_test_cases(): the manifest wins over front matter on one page.
        manifest_cases, claimed, _ = build_test_cases_from_manifests(
            repo_root, docs_tests_root, generated_dir, filter_test_name=filter_test_name
        )
        manifest_cases_by_doc: Dict[str, List[TestCase]] = {}
        for tc in manifest_cases:
            manifest_cases_by_doc.setdefault(tc.document.relative_to(repo_root).as_posix(), []).append(tc)
        for f in args.file:
            md_file = Path(f)
            if not md_file.is_absolute():
                md_file = repo_root / md_file
            try:
                rel_f = md_file.resolve().relative_to(repo_root).as_posix()
            except ValueError:
                rel_f = None
            # No key means a tested tree, or a path that is not a versioned doc
            # at all. Leave the second to the "no test metadata" warning below
            # rather than silently dropping it.
            untested = untested_tree_key(rel_f or f, tree_roots) if skip_untested else None
            if untested:
                skipped_trees[untested] = skipped_trees.get(untested, 0) + 1
                continue
            cases, docs = build_test_cases_from_file(repo_root, md_file, generated_dir, filter_test_name=filter_test_name)
            if rel_f is not None:
                cases = [c for c in cases if (rel_f, c.name.split("::")[0]) not in claimed]
                from_manifest = manifest_cases_by_doc.get(rel_f, [])
                cases.extend(from_manifest)
                if from_manifest:
                    docs = sorted(set(docs) | {rel_f})
            tested_docs.extend(docs)
            if not cases:
                if args.test and len(args.file) == 1:
                    logger.error("No test named '%s' found in %s", args.test, f)
                    return 1
                else:
                    logger.warning("No test metadata found in '%s'.", f)
                    continue
            test_cases.extend(cases)
        if skipped_trees:
            # Say so out loud. A quietly reduced test count reads as "everything
            # was covered" when it was not.
            logger.info(
                "Skipped %d file(s) in version trees that are not tested (%s).",
                sum(skipped_trees.values()),
                ", ".join(f"{k}: {n}" for k, n in sorted(skipped_trees.items())),
            )
        _, all_tested_documents, total_by_version, total_documents = build_test_cases(repo_root, args.docs_glob, generated_dir, docs_tests_root=docs_tests_root)
        tested_documents = sorted(set(tested_docs) | set(all_tested_documents))
    else:
        test_cases, tested_documents, total_by_version, total_documents = build_test_cases(repo_root, args.docs_glob, generated_dir, docs_tests_root=docs_tests_root)
    version_roots = manifest_version_roots(repo_root, docs_tests_root)

    # "schema" (config-vs-schema, no execution) has no cluster-based run path in this
    # script at all -- it has no prereq chain (nothing installs its CRDs) and no
    # assertion block, only the bare CR to validate statically. Running it through
    # run_test_case would just fail with "no matches for kind ..." against an empty
    # cluster. It's handled exclusively by doc_test_schema_check.py; exclude it here
    # unconditionally, not just when --types happens to ask for something else.
    schema_cases = [tc for tc in test_cases if tc.type == "schema"]
    test_cases = [tc for tc in test_cases if tc.type != "schema"]
    for tc in schema_cases:
        logger.debug(
            "Skipping %s::%s (type 'schema' has no cluster-based run path; use doc_test_schema_check.py)",
            tc.document.relative_to(repo_root).as_posix(), tc.name,
        )

    if args.types:
        allowed_types = {t.strip() for t in args.types.split(",") if t.strip()}
        # A warning, not an error: a content repo's workflow can still pass a
        # removed type (`functional,live`) for as long as it takes to update it,
        # and no scenario can declare one, so ignoring it changes nothing.
        unknown_types = sorted(allowed_types - set(TEST_TYPES))
        if unknown_types:
            logger.warning("--types names %s, which no scenario can have; ignoring. Use %s.",
                           ", ".join(unknown_types), " or ".join(TEST_TYPES))
        skipped = [tc for tc in test_cases if tc.type not in allowed_types]
        test_cases = [tc for tc in test_cases if tc.type in allowed_types]
        for tc in skipped:
            logger.debug("Skipping %s::%s (type '%s' not in --types %s)", tc.document.relative_to(repo_root).as_posix(), tc.name, tc.type, args.types)

    if args.list_tests:
        entries = [
            {"file": tc.document.relative_to(repo_root).as_posix(), "test": tc.name, "type": tc.type, "runner": tc.runner}
            for tc in test_cases
        ]
        print(json.dumps(entries))
        return 0

    # A scenario for another OS cannot run here: a macOS install guide run on a
    # Linux host would test the wrong thing and fail. CI sends each scenario to
    # a runner of its own OS, so this only drops tests from local runs.
    here = host_runner()
    for tc in [tc for tc in test_cases if tc.runner != here and not args.generate_only]:
        logger.warning(
            "SKIPPED (runner): %s::%s runs on %s, and this host is %s.",
            tc.document.relative_to(repo_root).as_posix(), tc.name, tc.runner, here,
        )
    if not args.generate_only:
        test_cases = [tc for tc in test_cases if tc.runner == here]

    if not test_cases:
        logger.info("No docs with test metadata found.")
        write_report(report_path, tested_documents, {}, total_documents, total_by_version, version_roots=version_roots)
        return 0

    unattached = load_annotation_reports(args.annotation_report)
    skipped: Dict[str, Dict[str, Any]] = {}
    runnable: List[TestCase] = []
    for test_case in test_cases:
        logger.debug("Generating script for %s::%s", test_case.document.relative_to(repo_root).as_posix(), test_case.name)
        inferred_version = infer_version_from_sources(test_case.sources, args.version)
        definition = {
            "name": sanitize_name(f"{test_case.document.stem}-{test_case.name}"),
            "main_file": test_case.document.relative_to(repo_root).as_posix(),
            "context": {
                "version": inferred_version,
                "product": args.product,
                "conditions": args.condition,
            },
            "options": DEFAULT_OPTIONS,
            "shell": test_case.shell,
            "check_output": test_case.check_output,
            "sources": [
                {
                    "file": src["file"],
                    "paths": [src["path"]],
                    **({"assert": src["assert"]} if src.get("assert") else {}),
                }
                for src in test_case.sources
            ],
            "output": {
                "script": test_case.script_path.relative_to(repo_root).as_posix(),
                "manifest": test_case.manifest_path.relative_to(repo_root).as_posix(),
            },
        }
        read = generate_script_and_manifest(
            repo_root, definition, test_case.script_path, test_case.manifest_path,
            docs_tests_root=docs_tests_root, upstream_root=upstream_root,
            upstream_version_for=upstream_version_for,
        )
        missing = unattached_for(test_case, read, unattached)
        if missing:
            key = f"{test_case.document.relative_to(repo_root).as_posix()}::{test_case.name}"
            skipped[key] = {"markup": [
                {"page": m.page.as_posix(), "kind": m.kind, "paths": ",".join(sorted(m.selectors)), "reason": m.reason}
                for m in missing
            ]}
            logger.warning("SKIPPED: %s: %d piece(s) of its test markup did not attach (needs update)", key, len(missing))
            continue
        runnable.append(test_case)
    test_cases = runnable
    write_job_summary(skipped)

    if args.generate_only:
        write_report(report_path, tested_documents, {}, total_documents, total_by_version, skipped, version_roots=version_roots)
        logger.info("Generated %d scripts from metadata", len(test_cases))
        logger.info("Wrote report scaffold: %s", report_path.relative_to(repo_root))
        return 0

    context_base_dir = generated_dir / "context"

    logger.info("Running %d test scenario(s)", len(test_cases))
    if args.keep_cluster and len(test_cases) > 1:
        logger.warning("--keep-cluster with %d scenarios will leave multiple clusters running.", len(test_cases))
    test_results: Dict[str, Dict] = {}
    kept_clusters: List[str] = []
    exit_code = 0
    for test_case in test_cases:
        doc_rel = test_case.document.relative_to(repo_root).as_posix()
        key = f"{doc_rel}::{test_case.name}"
        def run_once(test_case: TestCase = test_case) -> Dict:
            return run_test_case(repo_root, test_case, args.cluster_prefix, context_base_dir=context_base_dir, pause=args.pause, keep_cluster=args.keep_cluster)
        if args.keep_cluster or args.pause:
            # Both leave the failed attempt's cluster up for a person or a later
            # step to look at, so a rerun would collide with it.
            result = run_once()
        else:
            result = run_with_tool_crash_retry(run_once, key)
        result["type"] = test_case.type
        status_icon = "PASSED" if result.get("status") == "passed" else "FAILED"
        logger.info("%s: %s (%s)", status_icon, key, test_case.type)
        test_results[key] = result
        if args.keep_cluster and result.get("cluster"):
            kept_clusters.append(result["cluster"])
        if result.get("status") != "passed":
            exit_code = 1

    if args.keep_cluster and args.keep_cluster_file and kept_clusters:
        kept_path = Path(args.keep_cluster_file)
        if not kept_path.is_absolute():
            kept_path = repo_root / kept_path
        kept_path.parent.mkdir(parents=True, exist_ok=True)
        kept_path.write_text("\n".join(kept_clusters) + "\n", encoding="utf-8")
        logger.info("Wrote kept cluster name(s) to %s", kept_path)

    write_report(report_path, tested_documents, test_results, total_documents, total_by_version, skipped, version_roots=version_roots)
    logger.info("================= Test Results =================")
    # CI can write the report outside the site root (out/ beside docs-site).
    shown_path = report_path.relative_to(repo_root) if report_path.is_relative_to(repo_root) else report_path
    logger.info("Wrote report: %s", shown_path)
    passed_count = sum(1 for r in test_results.values() if r['status'] == 'passed')
    failed_count = sum(1 for r in test_results.values() if r['status'] != 'passed')
    logger.info("Test results: %d total, %d passed, %d failed, %d skipped (needs update)",
                len(test_cases) + len(skipped), passed_count, failed_count, len(skipped))
    if failed_count > 0:
        logger.info("Failed test results:")
        logger.debug("%s", yaml.safe_dump(test_results, sort_keys=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
