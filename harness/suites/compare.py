#!/usr/bin/env python3
"""Compare the outcomes of two runs of a suite.

  python3 harness/suites/compare.py A B [--json] [--flaky FILE | --no-flaky]

A and B are each a directory holding outcomes.json (what run.py writes:
<run directory>/<arm>/<suite>) or an outcomes file. Reported: the totals per
outcome on each side, every test whose outcome differs, and the tests only one
side has. Outcomes are compared, failure signatures are only shown.

Tests listed in baselines/<suite>.flaky.txt are left out of the comparison
when both sides are runs of that suite (--flaky FILE names another list, and
can be repeated; --no-flaky uses none).

Exit status: 0 no difference, 1 differences, 2 the comparison could not be made.
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import suitelib  # noqa: E402
from suitelib import HarnessError  # noqa: E402

SIGNATURE_WIDTH = 160


def describe(side):
    meta = side["meta"]
    parts = []
    if meta.get("arm"):
        parts.append("arm %s" % meta["arm"])
    if meta.get("suite"):
        parts.append("suite %s" % meta["suite"])
    parts += ["%s %s" % (k, v[:12]) for k, v in suitelib.provenance(meta).items()]
    if meta.get("start"):
        parts.append("started %s" % meta["start"])
    return "%s%s" % (side["path"], "  (%s)" % ", ".join(parts) if parts else "")


def flaky_ids(args, a, b):
    """(node ids to ignore, the files they came from)."""
    if args.no_flaky:
        return set(), []
    files = [Path(f) for f in args.flaky or []]
    for f in files:
        if not f.is_file():
            raise HarnessError("no flaky list at %s" % f)
    if not files:
        suite = a["meta"].get("suite")
        if suite and suite == b["meta"].get("suite"):
            default = suitelib.flaky_path(suite, args.baselines)
            if default.is_file():
                files = [default]
    ids = set()
    for f in files:
        ids |= suitelib.load_flaky(f)
    return ids, files


def render(report):
    out = []
    out.append("A: %s" % report["a"])
    out.append("B: %s" % report["b"])
    for w in report["warnings"]:
        out.append("WARNING: %s" % w)
    out.append("")

    ta, tb = report["totals"]["a"], report["totals"]["b"]
    names = [o for o in suitelib.OUTCOMES if o in ta or o in tb]
    names += sorted((set(ta) | set(tb)) - set(suitelib.OUTCOMES))
    width = max([len(n) for n in names] + [len("(all)")])
    out.append("%-*s  %8s  %8s" % (width, "outcome", "A", "B"))
    for n in names:
        out.append("%-*s  %8d  %8d" % (width, n, ta.get(n, 0), tb.get(n, 0)))
    out.append("%-*s  %8d  %8d" % (width, "(all)", sum(ta.values()), sum(tb.values())))
    out.append("")

    if report["flaky_files"]:
        out.append(
            "Ignored as known flaky: %d tests (%d of them differ here), from %s"
            % (
                len(report["ignored_flaky"]),
                len(report["ignored_flaky_differing"]),
                ", ".join(report["flaky_files"]),
            )
        )
    out.append("Differences: %d" % len(report["differences"]))
    for kind, n in sorted(report["transitions"].items(), key=lambda kv: (-kv[1], kv[0])):
        out.append("  %6d  %s" % (n, kind))

    def section(title, entries, show):
        out.append("")
        out.append("%s: %d" % (title, len(entries)))
        for d in entries:
            out.append("  " + show(d))
            for side in ("a", "b"):
                signature = d.get(side + "_signature")
                if signature:
                    out.append("      %s: %s" % (side.upper(), signature[:SIGNATURE_WIDTH]))

    section(
        "Outcome differs (A -> B)",
        report["differing"],
        lambda d: "%s -> %s  %s" % (d["a"], d["b"], d["nodeid"]),
    )
    section("Only in A", report["only_a"], lambda d: "%s  %s" % (d["a"], d["nodeid"]))
    section("Only in B", report["only_b"], lambda d: "%s  %s" % (d["b"], d["nodeid"]))
    return "\n".join(out) + "\n"


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="compare.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("a", metavar="A", help="results directory or outcomes file")
    p.add_argument("b", metavar="B", help="results directory or outcomes file")
    p.add_argument("--json", action="store_true", help="print the comparison as JSON instead of text")
    p.add_argument("--flaky", action="append", metavar="FILE", help="list of node ids to ignore (repeatable)")
    p.add_argument("--no-flaky", action="store_true", help="ignore no test")
    p.add_argument(
        "--baselines",
        default=str(suitelib.BASELINES_DIR),
        metavar="DIR",
        help="where <suite>.flaky.txt is looked up (default: baselines/)",
    )
    args = p.parse_args(argv)

    a = suitelib.load_outcomes(args.a)
    b = suitelib.load_outcomes(args.b)
    flaky, flaky_files = flaky_ids(args, a, b)
    report = suitelib.compare(a["tests"], b["tests"], flaky)
    report["a"] = describe(a)
    report["b"] = describe(b)
    blockers, warnings = suitelib.meta_problems(a["meta"], b["meta"])
    report["warnings"] = blockers + warnings
    report["flaky_files"] = [str(f) for f in flaky_files]
    if args.json:
        json.dump(report, sys.stdout, indent=1, sort_keys=True)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(render(report))
    return 1 if report["differences"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except HarnessError as e:
        print("compare.py: error: %s" % e, file=sys.stderr)
        sys.exit(2)
