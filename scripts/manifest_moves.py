#!/usr/bin/env python3
"""Follow moved pages in the test manifests (products/<product>/<mode>/tests.yaml).

`annotations.py refresh` follows a moved page for its annotation file, but the
scenarios that name the page live in tests.yaml. A `page:` that no longer
exists does not fail anything: the runner treats a page missing from a
version root as "added after that release" and skips the scenario there. When
the page is missing from EVERY tested root, the test has silently stopped
running. On 2026-12-11, 22 enterprise agentgateway functional scenarios had
been dropped that way for a month.

A missing page is matched to its new path in this order:

1. a git rename since the last refresh (the same diff the refresh reads), and
2. a live page whose front matter `aliases:` resolve to the old page's URL.
   Moves usually leave an alias behind for the old URL, and an alias also
   catches a move that git saw as a delete plus an add, or that happened
   before the last refresh.

Only `page:` refs are followed. A `source:` ref names a reused snippet, and
the reverse index finds its page wherever it moved.
"""
from __future__ import annotations

import posixpath
import re
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import yaml


def page_url(rel: str) -> str:
    """A page path relative to its version root -> its URL there, '/'-terminated.

    a/b/page.md -> a/b/page/, a/b/_index.md -> a/b/, _index.md -> ''.
    """
    rel = rel.strip("/")
    if rel.endswith(".md"):
        rel = rel[:-3]
    if rel == "_index":
        return ""
    if rel.endswith("/_index"):
        rel = rel[: -len("/_index")]
    return rel + "/"


def resolve_alias(rel: str, alias: str) -> Optional[str]:
    """The URL (relative to the version root) a relative alias on `rel` points at.

    Hugo resolves a relative alias against the PARENT of the page's URL: the
    base for a/b/page.md (URL a/b/page/) is a/b/, and for a/b/_index.md (URL
    a/b/) it is a/. Absolute aliases name a site path that includes the
    product and version, so they are left out rather than guessed at.
    """
    alias = str(alias).strip()
    if not alias or alias.startswith(("/", "http://", "https://")):
        return None
    url = page_url(rel).rstrip("/")
    base = posixpath.dirname(url)
    joined = posixpath.normpath(posixpath.join(base, alias)) if base else posixpath.normpath(alias)
    if joined.startswith(".."):
        return None
    return "" if joined == "." else joined.strip("/") + "/"


def _front_matter(text: str) -> dict:
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end < 0:
        return {}
    try:
        data = yaml.safe_load(text[3:end])
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def alias_index(root_dir: Path) -> Dict[str, Optional[str]]:
    """{old URL: page that carries the alias} for one version root.

    A URL that two pages both claim maps to None: ambiguous, so not followed.
    """
    index: Dict[str, Optional[str]] = {}
    for md in sorted(root_dir.rglob("*.md")):
        rel = md.relative_to(root_dir).as_posix()
        aliases = _front_matter(md.read_text(encoding="utf-8", errors="replace")).get("aliases") or []
        if isinstance(aliases, str):
            aliases = [aliases]
        for alias in aliases:
            url = resolve_alias(rel, alias)
            if url is None:
                continue
            index[url] = None if url in index and index[url] != rel else rel
    return index


def manifest_page_refs(data: dict) -> List[str]:
    """Every `page:` a manifest names: scenarios, their before steps, prerequisites, skips."""
    refs: List[str] = []

    def take(entry):
        if isinstance(entry, dict) and entry.get("page"):
            refs.append(str(entry["page"]).lstrip("/"))

    for entry in (data.get("scenarios") or {}).values():
        if isinstance(entry, dict):
            take(entry)
            for step in entry.get("before") or []:
                take(step)
    for entry in (data.get("prerequisites") or {}).values():
        take(entry)
    for entry in data.get("skip") or []:
        take(entry)
    return list(dict.fromkeys(refs))


def find_new_page(
    repo: Path, roots: Iterable[str], old: str, renames: Dict[str, Optional[str]],
    indexes: Dict[str, Dict[str, Optional[str]]],
) -> Tuple[Optional[str], str]:
    """(new page relative to its root, how it was found), or (None, '')."""
    roots = list(roots)
    for root in roots:
        new = renames.get(f"{root}/{old}")
        if new and new.startswith(root + "/") and (repo / new).is_file():
            return new[len(root) + 1:], "renamed"
    for root in roots:
        if root not in indexes:
            indexes[root] = alias_index(repo / root)
        new = indexes[root].get(page_url(old))
        if new and (repo / root / new).is_file():
            return new, "alias"
    return None, ""


def rewrite_page_ref(text: str, old: str, new: str) -> Tuple[str, int]:
    """Replace `page: <old>` with `page: <new>`, keeping indentation, list dashes and quotes."""
    pattern = re.compile(rf"^(\s*(?:-\s+)?page:\s*)(['\"]?){re.escape(old)}\2(\s*(?:#.*)?)$", re.M)
    return pattern.subn(lambda m: f"{m.group(1)}{m.group(2)}{new}{m.group(2)}{m.group(3)}", text)


def follow_manifest_moves(
    repo: Path, product_dir: Path, renames: Dict[str, Optional[str]], dry_run: bool = False,
) -> List[dict]:
    """Rewrite `page:` refs in one product's manifests whose page moved.

    Returns one entry per stale ref: {manifest, page, new, how}, with `new`
    None when no move was found. A ref that still exists in at least one
    tested root is left alone, so a page that is only in `main` (not yet
    released to `latest`) is not "moved".
    """
    # Lazy: doc_test_run pulls in the extractor, which refresh does not need otherwise.
    from doc_test_run import tested_versions, version_root

    results: List[dict] = []
    indexes: Dict[str, Dict[str, Optional[str]]] = {}
    for mpath in sorted(product_dir.glob("*/tests.yaml")):
        text = mpath.read_text(encoding="utf-8")
        data = yaml.safe_load(text) or {}
        mode = mpath.parent.name
        content_root = str(data.get("content_root") or "content/docs").strip("/")
        roots = [
            r for r in (version_root(content_root, mode, v) for v in tested_versions(data, repo))
            if (repo / r).is_dir()
        ]
        if not roots:
            continue
        changed = False
        for old in manifest_page_refs(data):
            if any((repo / r / old).is_file() for r in roots):
                continue
            new, how = find_new_page(repo, roots, old, renames, indexes)
            shown = mpath.relative_to(product_dir.parent.parent).as_posix() \
                if product_dir.parent.parent in mpath.parents else str(mpath)
            results.append({"manifest": shown, "page": old, "new": new, "how": how})
            if new:
                text, n = rewrite_page_ref(text, old, new)
                changed = changed or n > 0
        if changed and not dry_run:
            mpath.write_text(text, encoding="utf-8")
    return results
