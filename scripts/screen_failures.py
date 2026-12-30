#!/usr/bin/env python3
"""Decide, before the failure fixer's model runs, which failures it needs to see.

WHY: the daily fixer's model key has a spend cap, so each failure the
model reads costs room for another. This script takes the list from
collect_failures.py and takes out the failures that need no model:

1. ENVIRONMENT, BY PATTERN. A failure whose output shows one of the
   environment signatures in "Fixing a failing doc test" (step 3) in the
   README: a timeout or rate limit pulling an image, a registry or API rate
   limit, a missing credential, a cluster that never came up. The patterns are
   narrow on purpose. A product bug labelled `environment` is worse than a
   flake the model reads, so a pattern names the tool that writes the message
   (kind, kubectl, kubelet, the registry), never a bare status code: a rate
   limit guide's own test expects a 429.

2. UNCHANGED SINCE AN EARLIER VERDICT. A failure the model already called
   `product`, `environment` or `unknown` within the last MEMORY_DAYS days,
   whose step and output are the same (after NORMALIZERS take out timestamps,
   durations, addresses, and random pod suffixes). A `content` or `test`
   verdict WITH A FIX is never remembered: a fix is tried again every day.
   A `content` or `test` verdict with NO fix (the model found nothing to
   change, usually because an open fix already covers it) is remembered for
   NO_FIX_MEMORY_DAYS days only, tagged `no_fix`. Without that, the model read
   the same failure every day to say the same thing: in December 2026 one
   ext-auth failure, already fixed by an open pull request, went to the model
   on seven runs. The shorter window means that a fix that merged and did not
   help is looked at again soon.

3. OVER THE CAP, IN ROTATION. Of what is left, the first --max go to the
   model and the rest wait. The order is: never sent to the model first, then
   the one sent longest ago, then key order. The memory keeps, for every
   failure sent to the model, the date it was last sent, whatever the verdict
   (`remember` writes it, under ATTEMPTS_KEY). So three failures the model
   cannot fix do not hold the three places every day: the next day they go to
   the back, and the ones behind them get a turn. This is separate from rule
   2, which still skips only `product`, `environment` and `unknown`. With no
   memory, or one that cannot be read, the order is key order.

Every failure taken out in 1 or 2 still gets a row in the fixer's summary,
written by `merge` after the model runs, so the run's report lists it, tagged
`"screened": "pattern"` or `"screened": "memory"`.

    screen_failures.py screen   --failures collected.json --memory verdicts.json --today 2026-12-15 \\
                                --max 3 --out failures.json --state state.json --deferred deferred.json
    screen_failures.py merge    --state state.json --summary fix-summary.json --failures failures.json
    screen_failures.py remember --state state.json --summary fix-summary.json --memory verdicts.json \\
                                --today 2026-12-15 --out verdicts.json

The memory file maps a failure key to {"hash", "kind", "date", "reason"}, and
ATTEMPTS_KEY to {failure key: the date it was last sent to the model}.
`remember` with a --summary that does not exist records only those dates, for
a run whose fix check did not pass.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import pathlib
import re
import sys
from typing import Dict, List, Optional, Tuple

MEMORY_DAYS = 7
REMEMBERED_KINDS = {"product", "environment", "unknown"}
# Remembered only when the row has no fix (see rule 2), and for fewer days.
NO_FIX_KINDS = {"content", "test"}
NO_FIX_MEMORY_DAYS = 3
REASON_CHARS = 300
# The memory key that holds {failure key: date last sent to the model}. Not a
# failure key: those are `page::test`.
ATTEMPTS_KEY = "__attempted__"
# A date older than this is dropped, which only means "never sent": first in line.
ATTEMPT_DAYS = 60

# (name, pattern, needs_no_step). needs_no_step: the pattern counts only when
# the failure has no step, that is, it failed before the scenario's first
# step. A page's own `kind create cluster` step that fails is the page's.
_PULL_CAUSE = (r"(?:i/o timeout|TLS handshake timeout|context deadline exceeded|connection reset by peer"
               r"|toomanyrequests|429 Too Many Requests|unexpected status[^\n]*?: (?:429|5\d\d)\b)")
SIGNATURES: List[Tuple[str, "re.Pattern[str]", bool]] = [
    # kind create cluster failed (doc_test_run.py records its output as the
    # error, with no step).
    ("cluster never came up", re.compile(r"^ERROR: failed to create cluster\b", re.M), True),
    # kubectl and helm against a kind API server that is not there. The
    # wording is kubectl's own; a refused connection to a gateway or a
    # standalone agentgateway on localhost reads differently.
    ("API server unreachable", re.compile(
        r"The connection to the server (?:127\.0\.0\.1|localhost):\d+ was refused - did you specify the right host"
        r"|Kubernetes cluster unreachable: Get \"https://127\.0\.0\.1:\d+/"
        r"|Unable to connect to the server: (?:net/http: TLS handshake timeout|dial tcp 127\.0\.0\.1:\d+: )"), False),
    # An image pull that failed for a reason a rerun fixes. A pull that failed
    # with "not found" or "manifest unknown" is a wrong tag on the page, and is
    # not matched.
    ("image pull timeout or rate limit", re.compile(
        r"(?:ErrImagePull|ImagePullBackOff|[Ff]ailed to pull (?:and unpack )?image)[^\n]*?" + _PULL_CAUSE), False),
    ("registry rate limit", re.compile(
        r"toomanyrequests: You have reached your (?:unauthenticated )?pull rate limit"), False),
    ("GitHub API rate limit", re.compile(
        r"API rate limit exceeded for (?:user|installation|\d)|You have exceeded a secondary rate limit"), False),
    # A credential the CI environment did not provide (bash `set -u`).
    ("missing credential", re.compile(
        r"\b[A-Z][A-Z0-9_]*(?:API_KEY|TOKEN|SECRET|PASSWORD|LICENSE_KEY|CREDENTIALS)\b"
        r"(?:: unbound variable|: parameter null or not set)"), False),
]

try:  # The runner's own list of downloads a server refused for a moment.
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    from doc_test_run import _TRANSIENT_DOWNLOAD_RE  # noqa: E402
    SIGNATURES.append(("download refused (429/5xx)", _TRANSIENT_DOWNLOAD_RE, False))
except Exception:  # noqa: BLE001 -- screening works without it, just narrower
    pass

# Applied in order to the output before it is hashed.
NORMALIZERS: List[Tuple["re.Pattern[str]", str]] = [
    (re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"), "<ts>"),
    (re.compile(r"\b[IWEF]\d{4} "), "<klog> "),
    (re.compile(r"\b\d{1,2}:\d{2}:\d{2}(?:\.\d+)?\b"), "<time>"),
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"), "<uuid>"),
    (re.compile(r"\b(?:sha256:)?[0-9a-f]{12,}\b"), "<hex>"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"), "<ip>"),
    # Kubernetes' random suffixes use this alphabet: a ReplicaSet hash, then a pod's.
    (re.compile(r"-[bcdfghjklmnpqrstvwxz2456789]{8,10}(?=-[bcdfghjklmnpqrstvwxz2456789]{5}\b)"), "-<rs>"),
    (re.compile(r"(?<=[a-z0-9>])-[bcdfghjklmnpqrstvwxz2456789]{5}\b"), "-<rand>"),
    (re.compile(r"\b\d+(?:\.\d+)?(?:ms|µs|s|m|h|d)(?:\d+(?:\.\d+)?(?:ms|s|m))*\b"), "<dur>"),
    (re.compile(r"[ \t]+"), " "),
]


def failure_text(f: dict) -> str:
    return f"{f.get('output') or ''}\n{f.get('image_pull_errors') or ''}"


def signature(f: dict) -> Optional[Tuple[str, str]]:
    """(name, matched text) of the first environment signature the failure shows, or None."""
    if f.get("candidate") or f.get("type") == "schema":
        return None
    text = failure_text(f)
    for name, rx, needs_no_step in SIGNATURES:
        if needs_no_step and f.get("step"):
            continue
        m = rx.search(text)
        if m:
            return name, m.group(0).strip()[:200]
    return None


def normalize(text: str) -> str:
    for rx, repl in NORMALIZERS:
        text = rx.sub(repl, text)
    return "\n".join(l.strip() for l in text.splitlines() if l.strip())


def fingerprint(f: dict) -> str:
    """A hash of what the failure looks like: its step (not its line, which moves) and its normalized output."""
    step = f.get("step") or {}
    parts = [f.get("type") or "", step.get("kind") or "", step.get("file") or "",
             normalize(step.get("command") or ""), normalize(failure_text(f))]
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()[:20]


def load_json(path: Optional[str], default):
    if not path:
        return default
    p = pathlib.Path(path)
    if not p.exists():
        return default
    return json.loads(p.read_text(encoding="utf-8"))


def fresh(entry: dict, today: dt.date) -> bool:
    try:
        when = dt.date.fromisoformat(entry["date"])
    except (KeyError, TypeError, ValueError):
        return False
    days = NO_FIX_MEMORY_DAYS if entry.get("no_fix") else MEMORY_DAYS
    return 0 <= (today - when).days < days


def screenable(entry: dict) -> bool:
    """Whether a remembered verdict, or a screened row, may stand in for the model: never one with a fix."""
    if not isinstance(entry, dict) or entry.get("fix") or entry.get("files"):
        return False
    kind = entry.get("kind")
    return kind in REMEMBERED_KINDS or (entry.get("no_fix") is True and kind in NO_FIX_KINDS)


def attempts(memory, today: dt.date) -> Dict[str, str]:
    """{failure key: date last sent to the model}, without the entries that cannot be read or are too old."""
    raw = memory.get(ATTEMPTS_KEY) if isinstance(memory, dict) else None
    out: Dict[str, str] = {}
    if not isinstance(raw, dict):
        return out
    for key, value in raw.items():
        try:
            when = dt.date.fromisoformat(value)
        except (TypeError, ValueError):
            continue
        if 0 <= (today - when).days < ATTEMPT_DAYS:
            out[str(key)] = when.isoformat()
    return out


def rotate(to_model: List[dict], memory, today: dt.date) -> List[dict]:
    """Never sent first, then sent longest ago, then key order. Key order if the memory cannot be read."""
    by_key = sorted(to_model, key=lambda f: f["key"])
    try:
        last = attempts(memory, today)
        return sorted(by_key, key=lambda f: (last.get(f["key"], ""), f["key"]))
    except Exception:  # noqa: BLE001 -- fail safe: today's key order
        return by_key


def screen(failures: List[dict], memory: Dict[str, dict], today: dt.date, max_n: int) -> dict:
    """Split the failures. Returns {"to_model", "prescreened", "deferred", "hashes"}."""
    to_model: List[dict] = []
    prescreened: List[dict] = []
    hashes: Dict[str, str] = {}
    for f in sorted(failures, key=lambda x: x["key"]):
        h = fingerprint(f)
        hashes[f["key"]] = h
        sig = signature(f)
        if sig:
            name, matched = sig
            prescreened.append({"failure": f, "row": {
                "key": f["key"], "kind": "environment", "fix": False, "files": [], "screened": "pattern",
                "reason": f"Screened by pattern, no model run: {name} ({matched!r}).",
                "public_reason": f"Environment failure ({name}), screened by pattern."}})
            continue
        m = memory.get(f["key"])
        if isinstance(m, dict) and m.get("hash") == h and screenable(m) and fresh(m, today):
            verdict = f"{m['kind']} with no fix" if m.get("no_fix") else m["kind"]
            row = {"key": f["key"], "kind": m["kind"], "fix": False, "files": [], "screened": "memory",
                   "since": m["date"],
                   "reason": f"Unchanged since {m['date']}, verdict {verdict}: {m.get('reason') or ''}".strip(),
                   "public_reason": f"Unchanged since {m['date']}, verdict {verdict}."}
            if m.get("no_fix"):
                row["no_fix"] = True
            prescreened.append({"failure": f, "row": row})
            continue
        to_model.append(f)
    to_model = rotate(to_model, memory, today)
    deferred: List[dict] = []
    if max_n and max_n > 0 and len(to_model) > max_n:
        to_model, deferred = to_model[:max_n], to_model[max_n:]
    return {"to_model": to_model, "prescreened": prescreened, "deferred": deferred, "hashes": hashes}


def merge(state: dict, summary: dict, failures: List[dict]) -> Tuple[dict, List[dict]]:
    """Add the screened rows to the summary, and their failures to the list the fix check reads."""
    rows = summary.setdefault("failures", [])
    have_rows = {r.get("key") for r in rows}
    have_failures = {f.get("key") for f in failures}
    for p in state.get("prescreened") or []:
        row = p["row"]
        # Only report rows: never a fix, never a file, never a new-page kind.
        if not screenable(row):
            continue
        if row["key"] not in have_rows:
            rows.append(row)
        if row["key"] not in have_failures:
            failures.append(p["failure"])
    return summary, failures


def remember(state: dict, summary: dict, memory: Dict[str, dict], today: dt.date) -> Dict[str, dict]:
    """The memory to save: fresh entries kept, and this run's model verdicts added."""
    out = {k: v for k, v in memory.items() if k != ATTEMPTS_KEY and isinstance(v, dict) and fresh(v, today)}
    # Every failure this run sent to the model, whatever it decided: `screen`
    # puts the ones sent longest ago first.
    sent = attempts(memory, today)
    for key in state.get("to_model") or []:
        if isinstance(key, str):
            sent[key] = today.isoformat()
    hashes = state.get("hashes") or {}
    for r in summary.get("failures") or []:
        key = r.get("key")
        if r.get("screened") or key not in hashes:
            continue  # pattern rows are cheap to redo; memory rows keep their first date
        no_fix = r.get("kind") in NO_FIX_KINDS and not r.get("fix") and not r.get("files")
        if r.get("fix") or not (r.get("kind") in REMEMBERED_KINDS or no_fix):
            out.pop(key, None)  # a fix, or any other verdict, is tried again
            continue
        out[key] = {"hash": hashes[key], "kind": r["kind"], "date": today.isoformat(),
                    "reason": str(r.get("reason") or "")[:REASON_CHARS]}
        if no_fix:
            out[key]["no_fix"] = True
    if sent:
        out[ATTEMPTS_KEY] = sent
    return out


def write(path: str, data) -> None:
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("screen")
    s.add_argument("--failures", required=True, help="collect_failures.py output")
    s.add_argument("--memory", help="the verdict memory (missing = empty)")
    s.add_argument("--today", default=dt.date.today().isoformat())
    s.add_argument("--max", type=int, default=0, help="at most this many failures go to the model (0 = all)")
    s.add_argument("--out", required=True, help="the failures the model gets")
    s.add_argument("--state", required=True, help="screened rows and hashes, for merge and remember")
    s.add_argument("--deferred", help="the failures left for a later run")
    m = sub.add_parser("merge")
    m.add_argument("--state", required=True)
    m.add_argument("--summary", required=True, help="fix-summary.json, rewritten in place")
    m.add_argument("--failures", required=True, help="the failures list the fix check reads, rewritten in place")
    r = sub.add_parser("remember")
    r.add_argument("--state", required=True)
    r.add_argument("--summary", required=True)
    r.add_argument("--memory", help="the memory restored before the run (missing = empty)")
    r.add_argument("--today", default=dt.date.today().isoformat())
    r.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    today = dt.date.fromisoformat(getattr(args, "today", None) or dt.date.today().isoformat())

    if args.cmd == "screen":
        failures = load_json(args.failures, [])
        memory = load_json(args.memory, {})
        if not isinstance(memory, dict):
            print("::warning::verdict memory is not a JSON object; ignoring it")
            memory = {}
        res = screen(failures, memory, today, args.max)
        write(args.out, res["to_model"])
        write(args.state, {"prescreened": res["prescreened"], "hashes": res["hashes"],
                           "to_model": [f["key"] for f in res["to_model"]]})
        if args.deferred:
            write(args.deferred, res["deferred"])
        for p in res["prescreened"]:
            print(f"{p['row']['key']}: screened by {p['row']['screened']} as {p['row']['kind']}: {p['row']['reason']}")
        for f in res["deferred"]:
            print(f"{f['key']}: deferred to a later run (--max {args.max})")
        print(f"{len(failures)} failure(s): {len(res['prescreened'])} screened without the model, "
              f"{len(res['deferred'])} deferred, {len(res['to_model'])} to the model")
        return 0

    state = load_json(args.state, {})
    summary = load_json(args.summary, {})
    if args.cmd == "merge":
        failures = load_json(args.failures, [])
        summary, failures = merge(state, summary, failures)
        write(args.summary, summary)
        write(args.failures, failures)
        print(f"added {len(state.get('prescreened') or [])} screened row(s) to the summary")
        return 0

    memory = load_json(args.memory, {})
    if not isinstance(memory, dict):
        memory = {}
    out = remember(state, summary, memory, today)
    write(args.out, out)
    print(f"verdict memory: {len([k for k in out if k != ATTEMPTS_KEY])} failure(s) remembered, "
          f"{len(out.get(ATTEMPTS_KEY) or {})} with the date they were last sent to the model")
    return 0


if __name__ == "__main__":
    sys.exit(main())
