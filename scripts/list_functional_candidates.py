#!/usr/bin/env python3
"""List pages that could get a functional doc test, for the fixer agent.

A candidate is a `skip:` entry that:
  - has no `reason:`, the reason someone (or the agent) recorded for keeping
    the page skipped;
  - and is reported `could-be-functional` by doc_test_type_check.py: the page
    has commands to run, in every version root it is in. A page is often
    skipped while it has nothing to test, and steps added later would
    otherwise never be tested.

Or a scenario that:
  - scaffold_schema_tests.py added (it has a `scaffolded:` date), so the page
    is new and nobody has decided about a functional test for it yet;
  - is still `type: schema` only;
  - has no `functional:` key, the reason someone (or the agent) recorded for
    keeping it schema only;
  - and is reported `could-be-functional` by doc_test_type_check.py: the page
    has commands to run, in every version root it is in.

Older pages are left out on purpose. A schema-only page from before the
scaffolder may be schema only by a decision nobody wrote down, and the agent
would reconsider it every night. Give such a page a `functional:` reason, or
a `scaffolded:` date to put it in the queue.

The output has the shape of collect_failures.py's, so the fixer workflow adds
the rows to its failure list and every check that holds the agent to a
failure holds it to a candidate too:

    [{"suite": "<product>", "key": "<page>::<scenario>::functional",
      "page": "<content page>", "upstream_page": "<page a rebase shell pulls in, if any>",
      "test": "<scenario>", "type": "functional",
      "candidate": {"manifest": "products/<product>/<mode>/tests.yaml",
                    "scenario": "<scenario>", "scaffolded": "<date>",
                    "entry": {<the scenario's manifest entry, as it is now>}}}]

A skipped page's `candidate` has `"skip": {"page" | "source": ...}`, the
entry to replace, `"scaffolded": ""`, `"entry": {}`, and `scenario`, the name
a drafted test gets (`<page>-functional`).

Skipped pages first, then oldest `scaffolded:` first, at most --max per product.

Run it like the type check: from a docs-tests checkout, against the content
repo with the product's annotations attached.
"""
import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Dict

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import doc_test_schema_check  # noqa: E402
import doc_test_type_check as TC  # noqa: E402
from doc_test_run import _resolve_manifest_ref, load_test_manifests, tested_versions  # noqa: E402
from doc_test_extract import resolve_docs_tests_root  # noqa: E402
from reuse_consumers import build_reverse_index  # noqa: E402
from collect_failures import upstream_of  # noqa: E402


def functional_key(ref: Dict[str, str], taken) -> str:
    """The new scenario's name for a skipped page: `<page>-functional`."""
    stem = Path(next(iter(ref.values()))).with_suffix("")
    stem = stem.parent.name if stem.name == "_index" else stem.name
    key, n = f"{stem}-functional", 2
    while key in taken:
        key, n = f"{stem}-functional-{n}", n + 1
    return key


def candidates(repo_root: Path, docs_tests_root: Path, product: str, reverse_index, config_validator=None):
    rows = []
    for mpath, mode, data in load_test_manifests(docs_tests_root):
        if mpath.parent.parent.name != product:
            continue
        scenarios = data.get("scenarios") or {}
        queued = {k for k, e in scenarios.items()
                  if isinstance(e, dict) and e.get("scaffolded") and "functional" not in e
                  and TC._types(e) == ["schema"]}
        # A skipped page with commands and no `reason:` has no decision yet:
        # it was skipped before it had steps, or nobody wrote down why.
        skipped = [e for e in data.get("skip") or []
                   if isinstance(e, dict) and TC._own_ref(e) and not e.get("reason")]
        if not queued and not skipped:
            continue
        content_root = str(data.get("content_root") or "content/docs").strip("/")
        # The type check judges every scenario; only the queued ones matter here.
        only = dict(data, scenarios={k: scenarios[k] for k in queued}, skip=skipped)
        taken = set(scenarios)
        for f in TC.check_manifest(repo_root, mpath, mode, only, reverse_index, docs_tests_root, config_validator):
            if f.kind != "could-be-functional" or (f.scenario is not None and f.scenario not in queued):
                continue
            if f.scenario is None:
                name = functional_key(f.ref, taken)
                taken.add(name)
            else:
                name = f.scenario
            page = None
            for version in tested_versions(data, repo_root):
                if version not in f.versions:
                    continue
                page = _resolve_manifest_ref(f.ref, mode, version, reverse_index, mpath, name, content_root)
                if page:
                    break
            if not page:
                continue
            row = {"suite": product, "key": f"{page}::{name}::functional", "page": page}
            up = doc_test_schema_check._UPSTREAM
            if up.get("root"):
                upstream = upstream_of(page, repo_root, up.get("versions") or {}, up["root"])
                if upstream:
                    row["upstream_page"] = upstream
            if f.scenario is None:
                # The scenario does not exist yet. A skipped page sorts before
                # every scaffolded one: it has waited longer.
                cand = {"manifest": f.manifest, "scenario": name, "skip": f.ref, "scaffolded": "", "entry": {}}
            else:
                cand = {"manifest": f.manifest, "scenario": name,
                        "scaffolded": str(scenarios[name]["scaffolded"]),
                        # The entry as it is now: every attempt's edit starts from it.
                        "entry": {k: (str(v) if k == "scaffolded" else v) for k, v in scenarios[name].items()}}
            rows.append({**row, "test": name, "type": "functional", "candidate": cand})
    return sorted(rows, key=lambda r: (r["candidate"]["scaffolded"], r["key"]))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo-root", default=".", help="content repo, with annotations attached")
    ap.add_argument("--docs-tests-root", default=None)
    ap.add_argument("--product", required=True, help="products/<product>")
    ap.add_argument("--upstream-root", help="where {{< rebase >}} shells' content comes from")
    ap.add_argument("--upstream-versions", help="JSON version map, required with --upstream-root")
    ap.add_argument("--condition", action="append", default=[], metavar="NAME")
    ap.add_argument("--config-schema", help="standalone config.json, as in the type check")
    ap.add_argument("--max", type=int, default=3, help="at most this many candidates (default 3)")
    ap.add_argument("--out", required=True, help="write the candidates here as JSON")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s", stream=sys.stderr)

    repo_root = Path(args.repo_root).resolve()
    docs_tests_root = resolve_docs_tests_root(args.docs_tests_root)
    doc_test_schema_check._UPSTREAM.clear()
    doc_test_schema_check._UPSTREAM["conditions"] = args.condition
    if args.upstream_root:
        if not args.upstream_versions:
            ap.error("--upstream-root needs --upstream-versions")
        doc_test_schema_check._UPSTREAM["root"] = Path(args.upstream_root).resolve()
        doc_test_schema_check._UPSTREAM["versions"] = json.loads(args.upstream_versions)
    config = doc_test_schema_check.load_config_schema(Path(args.config_schema)) if args.config_schema else None

    rows = candidates(repo_root, docs_tests_root, args.product, build_reverse_index(repo_root), config)
    picked = rows[: max(0, args.max)]
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(picked, indent=2) + "\n", encoding="utf-8")
    for r in picked:
        print(f"{r['key']} ({'skipped' if r['candidate'].get('skip') else 'scaffolded ' + r['candidate']['scaffolded']})")
    print(f"{len(picked)} candidate(s) of {len(rows)} for {args.product}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
