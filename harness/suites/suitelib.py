"""Shared by run.py, compare.py and ratchet.py. Standard library only.

Vocabulary:

  arm       one way of running Hypothesis's tests (ARMS below).
  suite     a named set of test paths (run.py resolves the names).
  outcome   what one test did in one arm: one of OUTCOMES. In a comparison a
            test that one side does not have at all is MISSING there.
  leaf      a directory holding outcomes.json and meta.json for one arm and
            one suite; run.py writes <run directory>/<arm>/<suite>/.
"""

import json
import os
import re
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RESULTS_DIR = REPO / "results"
BASELINES_DIR = REPO / "baselines"
PLUGIN_DIR = Path(__file__).resolve().parent / "pytest_plugin"
PLUGIN_NAME = "suite_outcomes_plugin"

# venv under .venvs/, build tree under build/, and the engine flag.
ARMS = {
    "pristine": {"venv": "pristine", "tree": "hypothesis-pristine", "engine": None},
    "control": {"venv": "hegel", "tree": "hypothesis-hegel", "engine": None},
    "hegel": {"venv": "hegel", "tree": "hypothesis-hegel", "engine": "hegel"},
}
ENGINE_VAR = "HYPOTHESIS_ENGINE"

# passed/failed/error/skipped/xfailed/xpassed mean what pytest's summary line
# means by them. The rest are the harness's own:
#   timeout  the process running the test was killed at the per-test limit
#   crashed  the process running the test died for another reason
#   notrun   collected, but the run ended before the test produced a result
#   flaky    with --runs K, the K runs did not agree
OUTCOMES = (
    "passed",
    "failed",
    "error",
    "skipped",
    "xfailed",
    "xpassed",
    "timeout",
    "crashed",
    "notrun",
    "flaky",
)
MISSING = "missing"

SCHEMA = 1


class HarnessError(Exception):
    """A problem to report to the user in one message, without a traceback."""


# ---------------------------------------------------------------- JSON files


def write_json(path, obj):
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def read_events(events_dir):
    """Every event in events.*.jsonl. A line cut short by a kill is dropped."""
    events = []
    for path in sorted(Path(events_dir).glob("events.*.jsonl")):
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except ValueError:
                    continue
    return events


# ------------------------------------------------- events -> one outcome each


def _reduce_reports(reports):
    """One outcome from a test's setup/call/teardown reports, as pytest counts
    them, except that a test has exactly one outcome here: a failing call beats
    a failing setup or teardown, and either beats everything else."""

    def pick(when, outcome):
        for r in reports:
            if r.get("when") == when and r.get("outcome") == outcome:
                return r
        return None

    duration = round(sum(float(r.get("duration") or 0.0) for r in reports), 4)

    def result(outcome, report=None, signature=None):
        out = {"outcome": outcome, "duration": duration}
        if signature is None and report is not None:
            signature = report.get("signature")
        if signature:
            out["signature"] = signature
        return out

    r = pick("call", "failed")
    if r:
        return result("failed", r)
    r = pick("setup", "failed") or pick("teardown", "failed")
    if r:
        return result("error", r)
    r = pick("setup", "skipped") or pick("call", "skipped") or pick("teardown", "skipped")
    if r:
        return result("xfailed" if r.get("wasxfail") else "skipped", r)
    r = pick("call", "passed")
    if r:
        return result("xpassed" if r.get("wasxfail") else "passed", r)
    return result("notrun", signature="started, but no call report was written")


def _reduce_crash(crash, kill, timeout_s, aborted):
    out = {}
    elapsed = crash.get("elapsed")
    if elapsed is None and kill is not None:
        elapsed = kill.get("elapsed")
    if elapsed is not None:
        out["elapsed"] = elapsed
    in_flight = crash.get("inflight_nodeid") == crash.get("nodeid")
    if kill is not None:
        out["outcome"] = "timeout"
        out["signature"] = "killed by the harness watchdog at the per-test limit"
    elif in_flight and elapsed is not None and timeout_s and elapsed >= timeout_s - 1.0:
        out["outcome"] = "timeout"
        out["signature"] = "its process exited at the per-test limit"
    elif crash.get("source") == "run.py" and aborted:
        out["outcome"] = "notrun"
        out["signature"] = "in flight when the run was stopped"
    else:
        out["outcome"] = "crashed"
        out["signature"] = "the process running this test died"
    return out


def reduce_events(events, timeout_s=None, aborted=False):
    """Turn plugin events into {node id: {"outcome": ..., ...}}.

    Returns (tests, info); info carries the root directories and the number of
    collected tests the events mention.
    """
    collected = {}
    collect = {}
    reports = {}
    crashes = {}
    kills = {}
    rootdirs = set()
    for ev in events:
        kind = ev.get("kind")
        nodeid = ev.get("nodeid")
        if kind == "session":
            if ev.get("rootdir"):
                rootdirs.add(ev["rootdir"])
        elif kind == "collected":
            for n in ev.get("nodeids", ()):
                collected.setdefault(n, True)
        elif kind == "collect":
            prev = collect.get(nodeid)
            if prev is None or (prev["outcome"] != "failed" and ev.get("outcome") == "failed"):
                collect[nodeid] = ev
        elif kind == "test":
            reports.setdefault(nodeid, []).append(ev)
        elif kind == "crash":
            prev = crashes.get(nodeid)
            if prev is None or (prev.get("elapsed") is None and ev.get("elapsed") is not None):
                crashes[nodeid] = ev
        elif kind == "kill":
            kills[nodeid] = ev

    tests = {}
    for nodeid, ev in collect.items():
        out = {"outcome": "error" if ev.get("outcome") == "failed" else "skipped", "phase": "collect"}
        if ev.get("signature"):
            out["signature"] = ev["signature"]
        tests[nodeid] = out
    for nodeid, evs in reports.items():
        tests[nodeid] = _reduce_reports(evs)
    for nodeid, kill in kills.items():
        if nodeid not in crashes:
            crashes[nodeid] = {"kind": "crash", "nodeid": nodeid, "inflight_nodeid": nodeid}
    for nodeid, crash in crashes.items():
        tests[nodeid] = _reduce_crash(crash, kills.get(nodeid), timeout_s, aborted)
    for nodeid in collected:
        if nodeid not in tests:
            tests[nodeid] = {"outcome": "notrun", "signature": "collected, never started"}
    info = {"rootdirs": sorted(rootdirs), "collected": len(collected)}
    return tests, info


def merge_runs(runs):
    """K runs of the same suite -> one table. A test whose outcomes disagree
    (or that some runs lack) becomes "flaky" and keeps the list of outcomes."""
    merged = {}
    nodeids = set()
    for tests in runs:
        nodeids.update(tests)
    for nodeid in nodeids:
        seen = [tests.get(nodeid, {"outcome": MISSING}) for tests in runs]
        outcomes = [t["outcome"] for t in seen]
        if len(set(outcomes)) == 1:
            merged[nodeid] = dict(seen[0])
            continue
        out = {"outcome": "flaky", "outcomes": outcomes}
        for t in seen:
            if t["outcome"] != "passed" and t.get("signature"):
                out["signature"] = t["signature"]
                break
        merged[nodeid] = out
    return merged


def totals(tests):
    counts = Counter(t["outcome"] for t in tests.values())
    return {k: counts[k] for k in sorted(counts)}


# ------------------------------------------------------------ reading results


def load_outcomes(path):
    """Read a leaf directory or an outcomes file.

    Returns {"tests": {node id: {"outcome": ...}}, "meta": {...}, "path": Path}.
    Accepts run.py's outcomes.json and also a bare {node id: outcome} mapping.
    """
    path = Path(path)
    file = path / "outcomes.json" if path.is_dir() else path
    if not file.is_file():
        raise HarnessError("no outcomes at %s" % file)
    try:
        with open(file, encoding="utf-8") as f:
            data = json.load(f)
    except ValueError as e:
        raise HarnessError("%s is not valid JSON: %s" % (file, e))
    raw = data.get("tests", data) if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        raise HarnessError("%s: expected a JSON object of node id -> outcome" % file)
    tests = {}
    for nodeid, value in raw.items():
        if isinstance(value, str):
            value = {"outcome": value}
        if not isinstance(value, dict) or not isinstance(value.get("outcome"), str):
            raise HarnessError("%s: no outcome for %r" % (file, nodeid))
        tests[nodeid] = value
    meta = {}
    meta_file = file.with_name("meta.json")
    if file.name == "outcomes.json" and meta_file.is_file():
        try:
            with open(meta_file, encoding="utf-8") as f:
                meta = json.load(f)
        except ValueError as e:
            raise HarnessError("%s is not valid JSON: %s" % (meta_file, e))
    return {"tests": tests, "meta": meta, "path": file}


def _leaf_matches(directory, arm, suite):
    """Is `directory` (a run directory or a leaf) a source of arm/suite?"""
    directory = Path(directory)
    leaf = directory / arm / suite
    if (leaf / "outcomes.json").is_file():
        return leaf
    if (directory / "outcomes.json").is_file():
        try:
            with open(directory / "meta.json", encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, ValueError):
            return None
        if meta.get("arm") == arm and meta.get("suite") == suite:
            return directory
    return None


def find_results(arm, suite, dirs=None, results_dir=RESULTS_DIR):
    """The leaf directory to use for arm/suite.

    With `dirs` (run directories or leaves): the first one that has it. Without:
    the most recently started run under results/ that has it.
    """
    if dirs:
        for d in dirs:
            leaf = _leaf_matches(d, arm, suite)
            if leaf is not None:
                return leaf
        raise HarnessError(
            "no results for arm %r, suite %r in: %s" % (arm, suite, ", ".join(str(d) for d in dirs))
        )
    candidates = []
    for outcomes in Path(results_dir).glob("*/%s/%s/outcomes.json" % (arm, suite)):
        leaf = outcomes.parent
        started = ""
        try:
            with open(leaf / "meta.json", encoding="utf-8") as f:
                started = str(json.load(f).get("start") or "")
        except (OSError, ValueError):
            pass
        candidates.append((started, outcomes.stat().st_mtime, leaf))
    if not candidates:
        raise HarnessError(
            "no results for arm %r, suite %r under %s; run harness/suites/run.py --arm %s --suite %s"
            % (arm, suite, results_dir, arm, suite)
        )
    return max(candidates, key=lambda c: (c[0], c[1]))[2]


# ----------------------------------------------------------------- flaky list


def flaky_path(suite, baselines_dir=BASELINES_DIR):
    return Path(baselines_dir) / ("%s.flaky.txt" % suite)


def load_flaky(path):
    """Node ids to leave out of every comparison. One per line; blank lines and
    lines starting with # are skipped; anything after a TAB is a comment."""
    path = Path(path)
    if not path.is_file():
        return set()
    ids = set()
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            ids.add(line.split("\t", 1)[0].strip())
    return ids


# ----------------------------------------------------------------- comparing


def compare(a_tests, b_tests, flaky=()):
    """Every way the two tables differ.

    "differences" has one entry per node id not in `flaky` whose outcome is not
    the same on both sides; a side that lacks the test has outcome MISSING.
    """
    flaky = set(flaky)
    differences = []
    ignored = []
    ignored_differing = []
    for nodeid in sorted(set(a_tests) | set(b_tests)):
        a = a_tests.get(nodeid)
        b = b_tests.get(nodeid)
        a_outcome = a["outcome"] if a else MISSING
        b_outcome = b["outcome"] if b else MISSING
        if nodeid in flaky:
            ignored.append(nodeid)
            if a_outcome != b_outcome:
                ignored_differing.append(nodeid)
            continue
        if a_outcome == b_outcome:
            continue
        entry = {"nodeid": nodeid, "a": a_outcome, "b": b_outcome}
        if a and a.get("signature"):
            entry["a_signature"] = a["signature"]
        if b and b.get("signature"):
            entry["b_signature"] = b["signature"]
        differences.append(entry)
    transitions = Counter("%s -> %s" % (d["a"], d["b"]) for d in differences)
    return {
        "differences": differences,
        "differing": [d for d in differences if MISSING not in (d["a"], d["b"])],
        "only_a": [d for d in differences if d["b"] == MISSING],
        "only_b": [d for d in differences if d["a"] == MISSING],
        "transitions": {k: transitions[k] for k in sorted(transitions)},
        "totals": {"a": totals(a_tests), "b": totals(b_tests)},
        "ignored_flaky": ignored,
        "ignored_flaky_differing": ignored_differing,
        "flaky_not_in_results": sorted(flaky - set(a_tests) - set(b_tests)),
    }


PROVENANCE_KEYS = (
    ("hypothesis pin", ("pins", "hypothesis", "commit")),
    ("hegel pin", ("pins", "hegel", "commit")),
    ("tape", ("tape_hash", "all")),
    ("hypothesis", ("versions", "hypothesis")),
    ("hegeltest", ("versions", "hegeltest")),
    ("python", ("versions", "python")),
)


def _dig(meta, keys):
    for k in keys:
        if not isinstance(meta, dict):
            return None
        meta = meta.get(k)
    return meta


def provenance(meta):
    """The fields of a meta.json that say what was measured, as label -> text."""
    out = {}
    for label, keys in PROVENANCE_KEYS:
        value = _dig(meta, keys)
        if value is not None:
            out[label] = str(value)
    return out


def meta_problems(a_meta, b_meta, a_name="A", b_name="B"):
    """Reasons to distrust a comparison of these two runs: (blockers, warnings).

    A blocker makes the comparison say nothing about the arms: a run that is
    incomplete, or two runs of different Hypothesis commits or Pythons. The
    tape and the Hegel pin are only compared when neither side is the pristine
    arm, which depends on neither.
    """
    blockers = []
    warnings = []
    for name, meta in ((a_name, a_meta), (b_name, b_meta)):
        if meta and meta.get("complete") is False:
            blockers.append(
                "%s is an incomplete run (%s)" % (name, meta.get("incomplete_reason") or "see its meta.json")
            )
    if a_meta and b_meta:
        if a_meta.get("suite") != b_meta.get("suite"):
            blockers.append(
                "different suites: %s has %r, %s has %r"
                % (a_name, a_meta.get("suite"), b_name, b_meta.get("suite"))
            )
        pristine = "pristine" in (a_meta.get("arm"), b_meta.get("arm"))
        for label, keys in PROVENANCE_KEYS:
            if label == "hegeltest" or (pristine and label in ("hegel pin", "tape")):
                continue
            a, b = _dig(a_meta, keys), _dig(b_meta, keys)
            if a is not None and b is not None and a != b:
                text = "%s differs: %s has %s, %s has %s" % (label, a_name, a, b_name, b)
                (blockers if label in ("hypothesis pin", "hypothesis", "python") else warnings).append(text)
        a, b = _dig(a_meta, ("host", "node")), _dig(b_meta, ("host", "node"))
        if a is not None and b is not None and a != b:
            warnings.append("measured on different machines: %s on %s, %s on %s" % (a_name, a, b_name, b))
    return blockers, warnings


# ------------------------------------------------------------- baseline files


def baseline_path(suite, a, b, baselines_dir=BASELINES_DIR):
    return Path(baselines_dir) / ("%s.%s-vs-%s.txt" % (suite, a, b))


def parse_baseline(path):
    """{node id: (outcome in a, outcome in b, comment)} from a baseline file.

    Each entry is `node id <TAB> a <TAB> b [<TAB> # comment]`. Lines starting
    with # and blank lines are skipped.
    """
    entries = {}
    with open(path, encoding="utf-8") as f:
        for number, line in enumerate(f, 1):
            line = line.rstrip("\n")
            if not line.strip() or line.startswith("#"):
                continue
            fields = line.split("\t")
            comment = ""
            if len(fields) > 3:
                comment = "\t".join(fields[3:]).strip()
                if not comment.startswith("#"):
                    raise HarnessError(
                        "%s:%d: the fourth field has to start with '#', got %r" % (path, number, comment)
                    )
                comment = comment[1:].strip()
            if len(fields) < 3 or not all(field.strip() for field in fields[:3]):
                raise HarnessError(
                    "%s:%d: expected `node id<TAB>outcome<TAB>outcome[<TAB># comment]` "
                    "(the separators are tab characters)" % (path, number)
                )
            nodeid, a, b = (field.strip() for field in fields[:3])
            if nodeid in entries:
                raise HarnessError("%s:%d: %s is listed twice" % (path, number, nodeid))
            entries[nodeid] = (a, b, comment)
    return entries


def format_baseline(suite, a, b, entries, provenance_lines=()):
    """The text of a baseline file. `entries` is {node id: (a, b, comment)}."""
    lines = [
        "# Tests of suite %r whose outcome under arm %r differs from arm %r." % (suite, a, b),
        "# Fields, separated by tab characters: node id, outcome in %s, outcome in %s, then" % (a, b),
        "# an optional '# reason'. Only the reason is edited by hand; the rest is rewritten by",
        "#   python3 harness/suites/ratchet.py update --suite %s --a %s --b %s" % (suite, a, b),
        "# which keeps the reasons. See baselines/README.md.",
    ]
    for line in provenance_lines:
        lines.append("# " + line)
    for nodeid in sorted(entries):
        oa, ob, comment = entries[nodeid]
        if "\t" in nodeid or "\n" in nodeid or nodeid.startswith("#"):
            raise HarnessError("node id %r cannot be written to a baseline file" % nodeid)
        comment = " ".join(comment.split())
        line = "%s\t%s\t%s" % (nodeid, oa, ob)
        if comment:
            line += "\t# " + comment
        lines.append(line)
    return "\n".join(lines) + "\n"


_SLUG = re.compile(r"[^A-Za-z0-9_.-]+")


def slug(text):
    return _SLUG.sub("-", text.strip("/")).strip("-") or "suite"
