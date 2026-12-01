#!/usr/bin/env python3
"""Report which code blocks a pull request changed, and whether a doc test runs them.

Doc-test selection on a pull request is per page: a changed page runs every
test on that page. A green run then says "this page's tests still pass", not
"the lines this pull request changed work". This report closes that gap for
maintainers. It is read only, needs no cluster, and is not meant for authors.

For every markdown page the pull request changed, it compares the code blocks
at the base and head commits by fingerprint (the same fingerprint annotation
files use) and sorts each added or changed block into:

  runs         the block carries a `paths=` tag that a functional scenario runs
  schema only  the block is tagged, but only schema scenarios use the tag
  not tested   no tag reaches the block

It also flags hidden checks that may be stale: a hidden check on the page that
still contains a value (a URL path, a resource name) the pull request removed
from a changed block. Hidden checks often repeat a visible command instead of
running it, so when the visible command changes, the check keeps testing the
old one and stays green.

Usage:

  changed_block_coverage.py --repo ../website --base <sha> [--head <ref>] \\
      --product-dir products/agentgateway \\
      [--markdown out/coverage.md] [--json out/coverage.json]
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import annotations as ann_lib  # noqa: E402

RUNS, SCHEMA_ONLY, NOT_TESTED = "runs", "schema only", "not tested"

# What a block is, judged from its language and first line. Only commands and
# manifests are things a test could run; the rest is shown, never flagged.
COMMAND_LANGS = {"sh", "bash", "shell", "zsh"}
OUTPUT_LANGS = {"", "console", "text", "txt", "output", "plaintext", "log"}

# Values worth tracking from a removed line to a hidden check: URL paths and
# identifiers with a separator in them. Plain words match too much.
TOKEN = re.compile(r"(?<![/A-Za-z0-9_.-])/[A-Za-z][A-Za-z0-9_.\-/]{2,}"     # /path after a space or quote
                   r"|(?<=[A-Za-z0-9_}:])/[A-Za-z][A-Za-z0-9_.\-/]{2,}"     # /path after a host or $VAR
                   r"|\b[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)+\b")
# Fragments that show up everywhere and say nothing about a change.
TOKEN_NOISE = {"application/json", "content-type", "/dev/stdin", "/dev/null",
               "gateway.networking.k8s.io", "agentgateway.dev"}


# ---------------------------------------------------------------- git
def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout


def show(repo: Path, ref: Optional[str], path: str) -> str:
    """A file's text at `ref`, or in the working tree when `ref` is None. "" if absent."""
    if ref is None:
        p = repo / path
        return p.read_text(encoding="utf-8") if p.exists() else ""
    try:
        return git(repo, "show", f"{ref}:{path}")
    except subprocess.CalledProcessError:
        return ""


def changed_pages(repo: Path, base: str, head: Optional[str], two_dot: bool = False) -> List[Tuple[str, str]]:
    """(base path, head path) for every added, modified or renamed page.

    Three dots by default (changes since the merge base). In CI, the checkout is
    a shallow pull request merge commit whose first parent is the base, so two
    dots give the same answer without the history a merge base needs.
    """
    rng = [f"{base}{'..' if two_dot else '...'}{head}"] if head else [base]
    out = git(repo, "diff", "--name-status", "--find-renames", *rng, "--", "content", "assets")
    pages = []
    for line in out.splitlines():
        parts = line.split("\t")
        status = parts[0]
        if status.startswith("R"):
            old, new = parts[1], parts[2]
        elif status[0] in "AM":
            old = new = parts[1]
        else:
            continue
        if new.endswith(".md"):
            pages.append((old, new))
    return pages


# ---------------------------------------------------------------- scenarios
@dataclass
class TestIndex:
    """Which (page key, path) pairs a scenario runs, and how.

    A page key is ("source", <assets-relative path>) or ("page", mode, <path
    under the version root>), matching the two ways tests.yaml names a page.
    """
    functional: Set[Tuple] = field(default_factory=set)
    schema: Set[Tuple] = field(default_factory=set)
    keys: Set[Tuple] = field(default_factory=set)   # every page key any scenario touches


def _ref_key(ref: dict, mode: str) -> Optional[Tuple]:
    if "source" in ref:
        return ("source", ref["source"])
    if "page" in ref:
        return ("page", mode, ref["page"])
    return None


def _types(raw) -> Set[str]:
    if raw is None:
        return {"functional"}       # doc_test_run.py's default
    return set(raw if isinstance(raw, list) else [raw])


def load_tests(product_dir: Path) -> TestIndex:
    idx = TestIndex()
    for tf in sorted(product_dir.glob("*/tests.yaml")):
        data = yaml.safe_load(tf.read_text()) or {}
        mode = data.get("mode", tf.parent.name)
        prereqs = data.get("prerequisites", {}) or {}
        for sc in (data.get("scenarios", {}) or {}).values():
            types = _types(sc.get("type"))
            steps = [sc]
            # Steps that run first are executed, never schema-checked, so they
            # count as functional only when the scenario itself runs.
            pre = list(sc.get("before", []) or [])
            pre += [prereqs[n] for n in sc.get("needs", []) or [] if n in prereqs]
            for step, is_pre in [(s, False) for s in steps] + [(p, True) for p in pre]:
                key = _ref_key(step, mode)
                if key is None:
                    continue
                idx.keys.add(key)
                for path in str(step.get("path", "")).split(","):
                    path = path.strip()
                    if not path:
                        continue
                    if "functional" in types:
                        idx.functional.add((key, path))
                    if "schema" in types and not is_pre:
                        idx.schema.add((key, path))
    return idx


def page_keys(path: str) -> List[Tuple]:
    """The tests.yaml keys a repo path can appear under."""
    if path.startswith("assets/"):
        return [("source", path[len("assets/"):])]
    m = re.match(r"content/docs/([^/]+)/[^/]+/(.+)$", path)
    if m:
        return [("page", m.group(1), m.group(2))]
    return []


# ---------------------------------------------------------------- blocks
def block_text(page: ann_lib.Page, b: ann_lib.Block) -> List[str]:
    """A block's lines as text. `Block.lines` holds line hashes, not text."""
    return page.lines[b.opener + 1:b.close]


def block_kind(b: ann_lib.Block, text: List[str]) -> str:
    first = next((l.strip() for l in text if l.strip()), "")
    if b.lang in COMMAND_LANGS:
        return "command"
    if b.lang in ("yaml", "yml"):
        return "manifest" if re.match(r"(kubectl|cat|helm|oc)\b", first) else "snippet"
    if b.lang in OUTPUT_LANGS:
        return "output"
    return "other"


def tokens(lines: List[str]) -> Set[str]:
    out = set()
    for l in lines:
        for t in TOKEN.findall(l):
            t = t.rstrip(".,:;\"')")
            if len(t) >= 4 and t not in TOKEN_NOISE and not re.fullmatch(r"[\d.\-]+", t):
                out.add(t)
    return out


def changed_blocks(base: ann_lib.Page, head: ann_lib.Page) -> List[Tuple[int, Optional[int]]]:
    """(head block index, base block it replaced or None) for each added or changed block."""
    base_fps = [b.fp for b in base.blocks]
    head_fps = [b.fp for b in head.blocks]
    aligned = ann_lib.align(base_fps, head_fps)
    unchanged = {r[1] for r in aligned.values() if r[0] == "exact"}
    # Base blocks that did not survive, as replacement candidates for the
    # head blocks that are new. Each is used once, best match first.
    gone = [i for i, r in aligned.items() if r[0] != "exact"]
    out = []
    used: Set[int] = set()
    for j, hb in enumerate(head.blocks):
        if j in unchanged:
            continue
        best, best_i, best_local = -1.0, None, False
        for i in gone:
            if i in used or base.blocks[i].lang != hb.lang:
                continue
            # A base block between the same unchanged neighbors is the one this
            # block replaced, even when no line survived (a one-line curl whose
            # URL changed shares nothing with its old version).
            local = j in aligned[i][1]
            s = ann_lib.similarity(base.blocks[i].lines, hb.lines)
            if (local, s) > (best_local, best):
                best, best_i, best_local = s, i, local
        if best_i is not None and (best_local or best >= 0.3):
            used.add(best_i)
            out.append((j, best_i))
        else:
            out.append((j, None))
    return out


def hidden_texts(ann: dict, ann_file: Path) -> List[Tuple[str, str]]:
    """(label, full text) of each hidden check, reading externalized scripts too."""
    out = []
    for h in ann.get("hidden", []) or []:
        text = h.get("content", "") or ""
        if h.get("script"):
            p = ann_file.parent / h["script"]
            if p.exists():
                text += "\n" + p.read_text(encoding="utf-8")
        label = ann_lib.CANON_OPEN.match(text.strip().split("\n", 1)[0].strip())
        # Comments explain a check and often name the old value on purpose
        # ("the setup route matches only /openai"); only commands count.
        code = "\n".join(l for l in text.split("\n") if not l.lstrip().startswith("#"))
        out.append((label.group(1) if label else "hidden check", code))
    return out


# ---------------------------------------------------------------- report
@dataclass
class BlockRow:
    line: int
    lang: str
    kind: str
    status: str
    paths: str
    preview: str
    new: bool


@dataclass
class StaleHint:
    check: str
    tokens: List[str]
    block_line: int


@dataclass
class PageReport:
    path: str
    tested: bool
    blocks: List[BlockRow] = field(default_factory=list)
    stale: List[StaleHint] = field(default_factory=list)
    lost_tags: List[str] = field(default_factory=list)


def analyze_page(base_text: str, head_text: str, path: str, ann: Optional[dict],
                 ann_file: Optional[Path], idx: TestIndex) -> PageReport:
    base = ann_lib.parse(base_text, preview=False)
    head = ann_lib.parse(head_text, preview=False)
    keys = page_keys(path)
    rep = PageReport(path=path, tested=bool(ann) and any(k in idx.keys for k in keys))

    tagged: Dict[int, str] = {}
    if ann:
        _, placements, _ = ann_lib.attach(head_text, ann)
        for p in placements:
            if p.kind != "tag":
                continue
            if p.state == ann_lib.NEEDS_UPDATE:
                rep.lost_tags.append(p.label)
            elif p.at is not None:
                tagged[p.at] = p.label
    checks = hidden_texts(ann, ann_file) if ann and ann_file else []

    for j, i in changed_blocks(base, head):
        hb = head.blocks[j]
        paths = tagged.get(j, "")
        names = [x.strip() for x in paths.split(",") if x.strip()]
        if any((k, n) in idx.functional for k in keys for n in names):
            status = RUNS
        elif any((k, n) in idx.schema for k in keys for n in names):
            status = SCHEMA_ONLY
        else:
            status = NOT_TESTED
        text = block_text(head, hb)
        line = hb.opener + 1 + (len(head_text.split("\n")) - len(head.lines))
        first = next((l.strip() for l in text if l.strip()), "")
        rep.blocks.append(BlockRow(line=line, lang=hb.lang or "-", kind=block_kind(hb, text), status=status,
                                   paths=paths, preview=first[:70], new=i is None))
        if i is not None and checks:
            removed = tokens(block_text(base, base.blocks[i])) - tokens(text)
            for label, text in checks:
                hits = sorted(t for t in removed if t in text)
                if hits:
                    rep.stale.append(StaleHint(check=label, tokens=hits, block_line=line))
    # One hint per check, merging the blocks that point at it.
    merged: Dict[str, StaleHint] = {}
    for s in rep.stale:
        m = merged.setdefault(s.check, StaleHint(check=s.check, tokens=[], block_line=s.block_line))
        m.tokens = sorted(set(m.tokens) | set(s.tokens))
    rep.stale = list(merged.values())
    return rep


def flagged(b: BlockRow) -> bool:
    return b.status == NOT_TESTED and b.kind in ("command", "manifest")


def render_markdown(reports: List[PageReport], repo_url: str = "", head: str = "") -> str:
    tested = [r for r in reports if r.tested and r.blocks]
    untested = [r for r in reports if not r.tested and r.blocks]
    n_flag = sum(flagged(b) for r in tested for b in r.blocks)
    n_stale = sum(len(r.stale) for r in tested)

    def link(path, line=None):
        if not repo_url or not head:
            return f"`{path}`" + (f" line {line}" if line else "")
        anchor = f"#L{line}" if line else ""
        return f"[{path}{':' + str(line) if line else ''}]({repo_url}/blob/{head}/{path}{anchor})"

    out = ["## Changed-block coverage (maintainers only)", ""]
    if not tested and not untested:
        out.append("This pull request changes no code blocks.")
        return "\n".join(out) + "\n"
    out.append(f"- **{n_flag}** changed command or manifest blocks on tested pages are **not tested**.")
    out.append(f"- **{n_stale}** hidden checks may still test values this pull request removed.")
    out.append(f"- {len(untested)} changed pages have no doc tests at all (listed at the end).")
    out.append("")
    out.append("The doc tests can pass without running any of the blocks marked *not tested*. "
               "Nothing here blocks the pull request.")
    out.append("")
    for r in tested:
        out.append(f"### {link(r.path)}")
        out.append("")
        if r.stale:
            for s in r.stale:
                vals = ", ".join(f"`{t}`" for t in s.tokens)
                out.append(f"- :warning: The hidden check `{s.check}` still contains {vals}, "
                           f"which this pull request removed near line {s.block_line}. "
                           f"The check may be testing the old version of the step.")
            out.append("")
        if r.lost_tags:
            out.append(f"- A `paths=` tag lost its block: {', '.join(f'`{t}`' for t in r.lost_tags)}. "
                       "The Content pins check reports this too.")
            out.append("")
        out.append("| Line | Block | Status | Tag | First line |")
        out.append("|---|---|---|---|---|")
        for b in r.blocks:
            status = f"**{b.status}**" if flagged(b) else b.status
            what = f"{b.kind} (`{b.lang}`)" + (", new" if b.new else "")
            first = b.preview.replace("|", "\\|")
            out.append(f"| {link(r.path, b.line)} | {what} | {status} | {b.paths or '-'} | `{first}` |")
        out.append("")
    if untested:
        out.append("<details><summary>Changed pages with no doc tests</summary>")
        out.append("")
        for r in untested:
            out.append(f"- {link(r.path)} ({len(r.blocks)} changed blocks)")
        out.append("")
        out.append("</details>")
    return "\n".join(out) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", required=True, type=Path, help="content repo checkout")
    ap.add_argument("--base", required=True, help="base commit of the pull request")
    ap.add_argument("--head", help="head ref; default is the working tree")
    ap.add_argument("--product-dir", required=True, type=Path,
                    help="docs-tests product directory, holding annotations/ and <mode>/tests.yaml")
    ap.add_argument("--repo-url", default="", help="https://github.com/<owner>/<repo>, for links")
    ap.add_argument("--head-sha", default="", help="commit to link to; default is --head")
    ap.add_argument("--two-dot", action="store_true",
                    help="diff base..head instead of base...head; for a shallow merge-commit checkout")
    ap.add_argument("--markdown", type=Path)
    ap.add_argument("--json", type=Path)
    args = ap.parse_args(argv)

    idx = load_tests(args.product_dir)
    adir = args.product_dir / "annotations"
    reports = []
    for old, new in changed_pages(args.repo, args.base, args.head, args.two_dot):
        head_text = show(args.repo, args.head, new)
        base_text = show(args.repo, args.base, old)
        afile = ann_lib.annotation_path(adir, new)
        ann = ann_lib.load_annotation(afile) if afile.exists() else None
        reports.append(analyze_page(base_text, head_text, new, ann, afile if ann else None, idx))

    md = render_markdown(reports, args.repo_url, args.head_sha or args.head or "")
    if args.markdown:
        args.markdown.parent.mkdir(parents=True, exist_ok=True)
        args.markdown.write_text(md)
    else:
        sys.stdout.write(md)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps([asdict(r) for r in reports], indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
