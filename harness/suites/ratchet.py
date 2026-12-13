#!/usr/bin/env python3
"""Hold the differences between two arms to a checked-in list.

  python3 harness/suites/ratchet.py check  --suite SUITE --a ARM --b ARM [--results DIR ...]
  python3 harness/suites/ratchet.py update --suite SUITE --a ARM --b ARM [--results DIR ...]

The baseline is baselines/<suite>.<a>-vs-<b>.txt: one line for each test whose
outcome under arm a is not its outcome under arm b,

  node id <TAB> outcome in a <TAB> outcome in b [<TAB> # reason]

sorted by node id. A test only one arm has is listed with outcome "missing" on
the other side. Tests named in baselines/<suite>.flaky.txt are left out.

check   compares the differences found in the results with the baseline and
        fails unless they are exactly the same: a new difference fails it, a
        different pair of outcomes fails it, and so does a listed test that no
        longer differs, so that the list only gets shorter on purpose.
update  rewrites the baseline from the results. Reasons already written
        against a test are kept; the reasons of removed lines are printed.

--results takes run directories (what run.py's --out names, e.g.
results/<run-id>) or the <arm>/<suite> directories inside them; each arm is
taken from the first one that has it. Without --results each arm comes from
the most recently started run under results/ that has it.

Results that cannot say anything about the two arms are refused (--force
overrides): a run that meta.json marks incomplete, or two runs of different
Hypothesis commits or Python versions.

Exit status: 0 check passed, or update wrote the file; 1 check found that the
differences are not the baseline; 2 nothing could be decided (no baseline, no
results or refused results, malformed file).
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import suitelib  # noqa: E402
from suitelib import HarnessError  # noqa: E402

UPDATED_PREFIX = "Last updated against: "


def say(message=""):
    print(message, flush=True)


def provenance_line(meta):
    facts = suitelib.provenance(meta)
    if not facts:
        return None
    return UPDATED_PREFIX + ", ".join("%s %s" % (k, v[:12]) for k, v in facts.items())


def recorded_provenance(path):
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.startswith("#"):
                break
            text = line[1:].strip()
            if text.startswith(UPDATED_PREFIX):
                return text
    return None


def actual_differences(args, suite):
    """Load both arms and return ({node id: (a, b)}, signatures, provenance line)."""
    sides = {}
    for label, arm in (("a", args.a), ("b", args.b)):
        leaf = suitelib.find_results(arm, suite, args.results)
        sides[label] = suitelib.load_outcomes(leaf)
        say("%s = %-8s %s" % (label, arm, leaf))
    a, b = sides["a"], sides["b"]

    blockers, warnings = suitelib.meta_problems(a["meta"], b["meta"], "a", "b")
    for w in blockers + warnings:
        say("WARNING: %s" % w)
    if blockers and not args.force:
        raise HarnessError(
            "these two results cannot be held against a baseline: %s. "
            "Run the arms again, or pass --force to go on regardless" % "; ".join(blockers)
        )

    flaky_file = suitelib.flaky_path(suite, args.baselines)
    flaky = suitelib.load_flaky(flaky_file)
    report = suitelib.compare(a["tests"], b["tests"], flaky)
    if flaky:
        say(
            "ignoring %d known-flaky tests from %s (%d of them differ in these results)"
            % (len(flaky), flaky_file, len(report["ignored_flaky_differing"]))
        )
        for nodeid in report["flaky_not_in_results"]:
            say("note: %s is in the flaky list but in neither result" % nodeid)

    actual = {d["nodeid"]: (d["a"], d["b"]) for d in report["differences"]}
    signatures = {}
    for d in report["differences"]:
        signature = d.get("a_signature") or d.get("b_signature")
        if signature:
            signatures[d["nodeid"]] = signature
    now = {}
    for nodeid in set(a["tests"]) | set(b["tests"]):
        now[nodeid] = (
            a["tests"].get(nodeid, {}).get("outcome", suitelib.MISSING),
            b["tests"].get(nodeid, {}).get("outcome", suitelib.MISSING),
        )
    return actual, signatures, now, flaky, provenance_line(a["meta"])


def describe_gone(nodeid, now, flaky):
    if nodeid in flaky:
        return "now in the flaky list"
    if nodeid not in now:
        return "no longer in either result"
    return "now %s in both" % now[nodeid][0]


def split(actual, baseline):
    new = sorted(n for n in actual if n not in baseline)
    gone = sorted(n for n in baseline if n not in actual)
    changed = sorted(n for n in actual if n in baseline and baseline[n][:2] != actual[n])
    return new, gone, changed


def check(args, suite, path):
    if not path.is_file():
        raise HarnessError(
            "no baseline at %s; create it with: python3 harness/suites/ratchet.py update --suite %s --a %s --b %s"
            % (path, suite, args.a, args.b)
        )
    baseline = suitelib.parse_baseline(path)
    actual, signatures, now, flaky, current = actual_differences(args, suite)
    recorded = recorded_provenance(path)
    if recorded and current and recorded != current:
        say("note: the baseline says  %s" % recorded)
        say("      these results are   %s" % current[len(UPDATED_PREFIX) :])
    new, gone, changed = split(actual, baseline)
    say("baseline %s: %d entries; differences in these results: %d" % (path, len(baseline), len(actual)))

    if new:
        say("")
        say("NEW, differing but not in the baseline: %d" % len(new))
        for n in new:
            say("  + %s\t%s\t%s" % (n, actual[n][0], actual[n][1]))
            if n in signatures:
                say("      %s" % signatures[n][:160])
    if changed:
        say("")
        say("CHANGED, differing in another way than the baseline says: %d" % len(changed))
        for n in changed:
            say("  ~ %s\tbaseline %s/%s, now %s/%s" % (n, baseline[n][0], baseline[n][1], actual[n][0], actual[n][1]))
            if n in signatures:
                say("      %s" % signatures[n][:160])
    if gone:
        say("")
        say("GONE, in the baseline but no longer differing: %d" % len(gone))
        for n in gone:
            comment = "  # %s" % baseline[n][2] if baseline[n][2] else ""
            say("  - %s\tbaseline %s/%s, %s%s" % (n, baseline[n][0], baseline[n][1], describe_gone(n, now, flaky), comment))

    say("")
    if new or gone or changed:
        say(
            "FAIL: %s %s-vs-%s is not its baseline (%d new, %d changed, %d gone)."
            % (suite, args.a, args.b, len(new), len(changed), len(gone))
        )
        say("If this is intended, review it and run: python3 harness/suites/ratchet.py update --suite %s --a %s --b %s" % (suite, args.a, args.b))
        return 1
    say("OK: %s %s-vs-%s matches its baseline (%d known differences)." % (suite, args.a, args.b, len(baseline)))
    return 0


def update(args, suite, path):
    baseline = suitelib.parse_baseline(path) if path.is_file() else {}
    actual, _signatures, now, flaky, current = actual_differences(args, suite)
    new, gone, changed = split(actual, baseline)
    entries = {n: (a, b, baseline.get(n, ("", "", ""))[2]) for n, (a, b) in actual.items()}
    text = suitelib.format_baseline(suite, args.a, args.b, entries, [current] if current else [])

    for n in new:
        say("  + %s\t%s\t%s" % (n, actual[n][0], actual[n][1]))
    for n in changed:
        say("  ~ %s\t%s/%s -> %s/%s" % (n, baseline[n][0], baseline[n][1], actual[n][0], actual[n][1]))
    for n in gone:
        comment = "  # %s" % baseline[n][2] if baseline[n][2] else ""
        say("  - %s\t%s/%s, %s%s" % (n, baseline[n][0], baseline[n][1], describe_gone(n, now, flaky), comment))
    if entries and {args.a, args.b} == {"control", "pristine"}:
        say("WARNING: control and pristine are meant to behave identically; this baseline should be empty.")

    path.parent.mkdir(parents=True, exist_ok=True)
    unchanged = path.is_file() and path.read_text(encoding="utf-8") == text
    if not unchanged:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    say(
        "%s %s: %d entries (%d added, %d changed, %d removed)"
        % ("unchanged" if unchanged else "wrote", path, len(entries), len(new), len(changed), len(gone))
    )
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="ratchet.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("action", choices=("check", "update"))
    p.add_argument("--suite", required=True, help="suite name as run.py recorded it (a path is turned into its name)")
    p.add_argument("--a", required=True, choices=sorted(suitelib.ARMS), help="the arm under test, e.g. hegel or control")
    p.add_argument("--b", required=True, choices=sorted(suitelib.ARMS), help="the reference arm, e.g. pristine")
    p.add_argument("--results", nargs="+", metavar="DIR", help="run directories or <arm>/<suite> directories")
    p.add_argument("--baselines", default=str(suitelib.BASELINES_DIR), metavar="DIR", help="default: baselines/")
    p.add_argument(
        "--force",
        action="store_true",
        help="go on with results that are incomplete, or that were measured on "
        "different Hypothesis commits or Pythons",
    )
    args = p.parse_args(argv)
    if args.a == args.b:
        p.error("--a and --b must be different arms")
    suite = suitelib.slug(args.suite)
    path = suitelib.baseline_path(suite, args.a, args.b, args.baselines)
    say("ratchet %s: suite %s, %s vs %s" % (args.action, suite, args.a, args.b))
    return check(args, suite, path) if args.action == "check" else update(args, suite, path)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except HarnessError as e:
        print("ratchet.py: error: %s" % e, file=sys.stderr)
        sys.exit(2)
