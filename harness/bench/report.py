#!/usr/bin/env python3
"""Compare two arms of the bench.

    python3 harness/bench/report.py A.jsonl B.jsonl            # plain text
    python3 harness/bench/report.py A.jsonl B.jsonl --md       # Markdown
    python3 harness/bench/report.py A.jsonl B.jsonl --json     # machine-readable

Standard library only. A is the first file, B the second; every ratio is
A divided by B, and "A wins" means A needed fewer test calls on that seed.
If `<arm>.meta.json` lies next to a file it is read for the load average.

Exit codes: 0 report written; 2 a file is missing or holds no records;
with --strict, 3 unless every trust check passed (anything marked not
trustworthy, timings not trustworthy, or could not check).
"""

import argparse
import collections
import json
import math
import os
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from run import ARMS  # noqa: E402

EXIT_OK = 0
EXIT_INPUT = 2
EXIT_UNTRUSTED = 3

ARM_MEANING = {
    "pristine": "upstream Hypothesis, its own Python engine",
    "control": "patched Hypothesis with the engine flag unset: the Python engine, should equal pristine",
    "hegel": "patched Hypothesis on libhegel, whole strategies generated natively",
    "hegel-interactive": "patched Hypothesis on libhegel, every draw interactive (HYPOTHESIS_HEGEL_BATCH=0)",
}
BAD_OUTCOMES = ("error", "timeout", "crash")
ENGINE_FLAGS = ("HYPOTHESIS_ENGINE", "HYPOTHESIS_HEGEL_BATCH")
# A generation ratio is called noisy when either arm's repeats spread by more
# than this fraction of its best, or when an arm has fewer than three repeats.
NOISY_SPREAD = 0.10
# Example sizes that differ by more than this fraction make ms/example a
# comparison of different work.
SIZE_MISMATCH = 0.10

# Severities of what the checks find. UNTRUSTED: the comparison is wrong or
# unfair. TIMING: seconds and ms are, call counts are not affected.
# UNVERIFIED: a check could not be made. NOTE: worth knowing, nothing more.
UNTRUSTED = "untrustworthy"
TIMING = "timing"
UNVERIFIED = "unverified"
NOTE = "note"


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------


def load(path):
    records = {}
    duplicates = 0
    garbage = 0
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                garbage += 1
                continue
            if not isinstance(obj, dict) or obj.get("type") != "record":
                continue
            key = (obj.get("kind"), obj.get("case"), obj.get("seed"))
            if key in records:
                duplicates += 1
            records[key] = obj
    meta = None
    meta_path = path[: -len(".jsonl")] + ".meta.json" if path.endswith(".jsonl") else None
    if meta_path and os.path.exists(meta_path):
        try:
            with open(meta_path, encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, ValueError):
            meta = None
    return {
        "path": path,
        "records": list(records.values()),
        "duplicates": duplicates,
        "garbage": garbage,
        "meta": meta,
    }


def dig(obj, *keys):
    for key in keys:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def distinct(records, *keys):
    """Distinct values of a nested field, in a stable order."""
    seen = {}
    for record in records:
        value = dig(record, *keys)
        seen.setdefault(json.dumps(value, sort_keys=True), value)
    return [seen[k] for k in sorted(seen)]


def one(values):
    """The single value of a field, or a marker when records disagree."""
    if not values:
        return None
    return values[0] if len(values) == 1 else "MIXED: " + " | ".join(str(v) for v in values)


def identity(side):
    records = side["records"]
    real = [r for r in records if not r.get("synthetic")]
    basis = real or records
    hunts = [r for r in basis if r.get("kind") == "hunt"]
    gens = [r for r in basis if r.get("kind") == "gen"]
    libhegel = [v for v in distinct(basis, "versions", "libhegel") if v is not None]
    return {
        "path": side["path"],
        "arm": distinct(records, "arm"),
        "flags": distinct(
            [{"f": {flag: dig(r, "env", flag) for flag in ENGINE_FLAGS}} for r in basis], "f"
        ),
        "python": distinct(basis, "versions", "python"),
        "implementation": distinct(basis, "versions", "implementation"),
        "hypothesis": distinct(basis, "versions", "hypothesis"),
        "hegeltest": distinct(basis, "versions", "hegeltest"),
        "libhegel": libhegel,
        "pin_hypothesis": distinct(records, "run", "pins", "hypothesis"),
        "pin_hegel": distinct(records, "run", "pins", "hegel"),
        "stamps": distinct(records, "run", "pins", "stamps"),
        "machine": distinct(records, "run", "machine"),
        "run_id": distinct(records, "run", "id"),
        "digest": distinct(real, "harness_digest"),
        "hunt_max_examples": distinct(hunts, "settings", "max_examples"),
        "hunt_phases": distinct(hunts, "settings", "phases"),
        "constants": distinct(basis, "settings", "constants"),
        "timeout": distinct(basis, "settings", "timeout"),
        "gen_repeats": distinct(gens, "settings", "repeats"),
        "gen_examples": {
            r.get("case"): dig(r, "settings", "examples") for r in gens
        },
        "hunt_concurrency": distinct([r for r in records if r.get("kind") == "hunt"], "run", "concurrent"),
        "records": len(records),
        "outcomes": dict(collections.Counter(r.get("outcome", "error") for r in records)),
        "loadavg_start": dig(side["meta"], "loadavg_start"),
        "loadavg_end": dig(side["meta"], "loadavg_end"),
    }


# --------------------------------------------------------------------------
# Trust
# --------------------------------------------------------------------------


def minable(constant):
    return not (isinstance(constant, int) and -100 < constant < 100)


def check_side(name, side, ident, issues):
    def add(severity, message):
        issues.append({"severity": severity, "message": f"{name}: {message}"})

    records = side["records"]
    for field, label in (
        ("arm", "arm labels"),
        ("flags", "engine flags"),
        ("python", "Python versions"),
        ("hypothesis", "Hypothesis versions"),
        ("hegeltest", "hegeltest versions"),
        ("libhegel", "libhegel versions"),
        ("pin_hypothesis", "Hypothesis pins"),
        ("pin_hegel", "Hegel pins"),
        ("stamps", "build stamps"),
        ("digest", "versions of the harness (cases.py, worker.py)"),
        ("hunt_max_examples", "hunt example budgets"),
        ("hunt_phases", "hunt phases"),
        ("constants", "constants modes"),
    ):
        if len(ident[field]) > 1:
            add(UNTRUSTED, f"the file mixes {len(ident[field])} different {label}: {ident[field]}")
    if len(ident["machine"]) > 1:
        add(TIMING, f"the file mixes records from {len(ident['machine'])} machines")

    arm = ident["arm"][0] if len(ident["arm"]) == 1 else None
    if arm in ARMS:
        expected = {flag: ARMS[arm]["env"].get(flag) for flag in ENGINE_FLAGS}
        for flags in ident["flags"]:
            if flags != expected:
                add(UNTRUSTED, f"arm {arm!r} should run with {expected} but records show {flags}")
    elif arm is not None:
        add(UNVERIFIED, f"arm label {arm!r} is not one the driver knows; its flags were not checked")

    # Did the flag take effect? The worker reports whether the binding loaded.
    flag_set_not_loaded = 0
    loaded_without_flag = 0
    unverified_constants = 0
    not_mined = set()
    leaking = set()
    for r in records:
        if r.get("synthetic") or r.get("outcome") in BAD_OUTCOMES:
            continue
        wants_hegel = dig(r, "env", "HYPOTHESIS_ENGINE") == "hegel"
        if "engine_loaded" in r:
            if wants_hegel and not r["engine_loaded"]:
                flag_set_not_loaded += 1
            if not wants_hegel and r["engine_loaded"]:
                loaded_without_flag += 1
        if wants_hegel or r.get("kind") != "hunt":
            continue
        # Python engine: is the constant miner seeing what the harness intends?
        constants = r.get("constants") or {}
        visible = constants.get("mode") == "visible"
        declared = [c for c in constants.get("declared") or [] if minable(c)]
        if constants.get("pool_size") is None:
            unverified_constants += 1
            continue
        if visible and declared and constants.get("declared_mined") is False:
            not_mined.add(r.get("case"))
        if constants["pool_size"] != (len(declared) if visible else 0):
            leaking.add(r.get("case"))
    if flag_set_not_loaded:
        add(UNTRUSTED, f"{flag_set_not_loaded} record(s) have HYPOTHESIS_ENGINE=hegel but the libhegel "
            "binding was never loaded: the flag had no effect")
    if loaded_without_flag:
        add(UNTRUSTED, f"{loaded_without_flag} record(s) loaded the libhegel binding without the engine flag")
    if not_mined:
        add(UNTRUSTED, "constants mode is visible but the Python engine's miner did not see the declared "
            f"constants of: {', '.join(sorted(not_mined))}")
    if leaking:
        add(UNTRUSTED, "the Python engine's miner saw a different number of local constants than declared "
            f"(harness literals leaking, or several cases in one process) for: {', '.join(sorted(leaking))}")
    if unverified_constants:
        add(UNVERIFIED, f"what the Python engine's constant miner saw could not be checked for "
            f"{unverified_constants} record(s)")

    bad = collections.Counter(
        (r.get("case"), r.get("outcome")) for r in records if r.get("outcome") in BAD_OUTCOMES
    )
    if bad:
        detail = ", ".join(f"{case} {outcome} x{n}" for (case, outcome), n in sorted(bad.items()))
        add(NOTE, f"{sum(bad.values())} record(s) are errors, timeouts or crashes ({detail}); "
            "they count as not found and are left out of the paired comparison")
    if side["duplicates"]:
        add(NOTE, f"{side['duplicates']} duplicate (case, seed) record(s); the last one of each was used")
    if side["garbage"]:
        add(NOTE, f"{side['garbage']} line(s) were not JSON and were skipped")
    if None in ident["pin_hypothesis"] or None in ident["pin_hegel"] or None in ident["machine"]:
        add(UNVERIFIED, "records without submodule pins or machine (worker run by hand?): "
            "neither can be checked against the other file")

    concurrency = [c for c in ident["hunt_concurrency"] if c and c > 1]
    if concurrency:
        add(TIMING, f"hunts ran {max(concurrency)} at a time (--jobs): their seconds are not comparable")
    meta = side["meta"]
    if meta is None:
        add(UNVERIFIED, "no meta file next to the results: the load average during the run is unknown")
    else:
        if meta.get("load_warning"):
            add(TIMING, f"the load average at the start was {meta.get('loadavg_start')}: the machine was not idle")
        if meta.get("load_warning_end"):
            add(TIMING, f"the load average at the end was {meta.get('loadavg_end')}: something else was running")
        if meta.get("interrupted") or meta.get("finished") is None:
            add(NOTE, "the run was interrupted or did not finish; results are partial")


def known(values):
    return [v for v in values if v is not None]


def check_pair(a, b, ia, ib, issues):
    def add(severity, message):
        issues.append({"severity": severity, "message": message})

    for field, label in (
        ("python", "Python version"),
        ("implementation", "Python implementation"),
        ("hypothesis", "Hypothesis version"),
        ("pin_hypothesis", "pin of upstream/hypothesis"),
        ("pin_hegel", "pin of upstream/hegel"),
        ("stamps", "build stamps"),
        ("digest", "version of the harness (cases.py, worker.py)"),
        ("hunt_max_examples", "hunt example budget"),
        ("hunt_phases", "hunt phases"),
        ("constants", "constants mode"),
    ):
        # A value nobody recorded (None) cannot be compared; check_side says so.
        va, vb = known(ia[field]), known(ib[field])
        if va and vb and va != vb:
            add(UNTRUSTED, f"{label} differs: A {one(va)}, B {one(vb)}")
    for field, label in (("hegeltest", "hegeltest version"), ("libhegel", "libhegel version")):
        # None is expected here: the pristine venv has no binding at all.
        va, vb = known(ia[field]), known(ib[field])
        if va and vb and va != vb:
            add(UNTRUSTED, f"{label} differs: A {one(va)}, B {one(vb)}")
    if known(ia["machine"]) and known(ib["machine"]) and ia["machine"] != ib["machine"]:
        add(TIMING, f"the two files come from different machines: A {one(ia['machine'])}, B {one(ib['machine'])}. "
            "Times and their ratios mean nothing across machines")
    for case in sorted(set(ia["gen_examples"]) & set(ib["gen_examples"])):
        if ia["gen_examples"][case] != ib["gen_examples"][case]:
            add(UNTRUSTED, f"generation case {case} ran with different examples per run: "
                f"A {ia['gen_examples'][case]}, B {ib['gen_examples'][case]}")
    if ia["gen_repeats"] and ib["gen_repeats"] and ia["gen_repeats"] != ib["gen_repeats"]:
        add(NOTE, f"repeats per generation case differ: A {one(ia['gen_repeats'])}, B {one(ib['gen_repeats'])}")
    if ia["timeout"] and ib["timeout"] and ia["timeout"] != ib["timeout"]:
        add(NOTE, f"time limits differ: A {one(ia['timeout'])}, B {one(ib['timeout'])}")
    if ia["arm"] == ib["arm"]:
        add(NOTE, f"both files are arm {one(ia['arm'])}: this reads as a noise floor, not as a comparison")
    if ia["run_id"] and ib["run_id"] and ia["run_id"] != ib["run_id"]:
        add(NOTE, f"the files come from different runs ({one(ia['run_id'])} and {one(ib['run_id'])}): "
            "nothing may have been rebuilt or changed between them")

    keys_a = {(r.get("kind"), r.get("case"), r.get("seed")) for r in a["records"]}
    keys_b = {(r.get("kind"), r.get("case"), r.get("seed")) for r in b["records"]}
    if keys_a != keys_b:
        add(NOTE, f"{len(keys_a - keys_b)} (case, seed) item(s) are only in A and {len(keys_b - keys_a)} only in B; "
            "rates use each file's own items, the paired comparison uses the common ones")


# --------------------------------------------------------------------------
# Statistics
# --------------------------------------------------------------------------


def quartiles(values):
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    if len(values) == 1:
        q1 = med = q3 = values[0]
    else:
        q1, med, q3 = statistics.quantiles(values, n=4, method="inclusive")
    return {"min": values[0], "q1": q1, "median": med, "q3": q3, "max": values[-1], "n": len(values)}


def hunt_stats(records):
    found = [r for r in records if r.get("outcome") == "found"]
    minimal = sum(1 for r in found if r.get("minimal"))
    finals = collections.Counter(r.get("final_repr") for r in found if r.get("final_repr") is not None)
    mode = finals.most_common(1)
    find = quartiles([r.get("find_seconds") for r in found])
    shrink = quartiles([r.get("shrink_seconds") for r in found])
    return {
        "n": len(records),
        "found": len(found),
        "found_rate": len(found) / len(records) if records else None,
        "bad": sum(1 for r in records if r.get("outcome") in BAD_OUTCOMES),
        "found_at": quartiles([r.get("found_at") for r in found]),
        "shrink_calls": quartiles([r.get("shrink_calls") for r in found]),
        "total_calls": quartiles([r.get("calls") for r in found]),
        "minimal": minimal,
        "minimal_rate": minimal / len(found) if found else None,
        "find_seconds_median": find["median"] if find else None,
        "shrink_seconds_median": shrink["median"] if shrink else None,
        "final_mode": {"repr": mode[0][0], "count": mode[0][1]} if mode else None,
    }


def sign_test(wins, losses):
    """Two-sided exact binomial p-value for wins against losses, ties dropped."""
    n = wins + losses
    if n == 0:
        return None
    k = min(wins, losses)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / 2**n
    return min(1.0, 2 * tail)


def paired(a_records, b_records):
    """Per-seed comparison on total test calls. A seed where one arm found
    the bug and the other did not is a win for the one that found it; where
    neither did, a tie. Errors, timeouts and crashes are left out."""
    b_by_key = {(r.get("case"), r.get("seed")): r for r in b_records}
    a_wins = b_wins = ties = excluded = 0
    for ra in a_records:
        rb = b_by_key.get((ra.get("case"), ra.get("seed")))
        if rb is None:
            continue
        if ra.get("outcome") in BAD_OUTCOMES or rb.get("outcome") in BAD_OUTCOMES:
            excluded += 1
            continue
        fa, fb = ra.get("outcome") == "found", rb.get("outcome") == "found"
        if fa and fb:
            ca, cb = ra.get("calls"), rb.get("calls")
            if ca == cb:
                ties += 1
            elif ca < cb:
                a_wins += 1
            else:
                b_wins += 1
        elif fa:
            a_wins += 1
        elif fb:
            b_wins += 1
        else:
            ties += 1
    return {
        "a_wins": a_wins,
        "b_wins": b_wins,
        "ties": ties,
        "excluded": excluded,
        "pairs": a_wins + b_wins + ties,
        "p_sign": sign_test(a_wins, b_wins),
    }


def hunt_tables(a, b):
    a_hunts = [r for r in a["records"] if r.get("kind") == "hunt"]
    b_hunts = [r for r in b["records"] if r.get("kind") == "hunt"]

    def group(records, key):
        groups = collections.OrderedDict()
        for r in records:
            for k in key(r):
                groups.setdefault(k, []).append(r)
        return groups

    def table(key):
        ga, gb = group(a_hunts, key), group(b_hunts, key)
        rows = collections.OrderedDict()
        for name in list(ga) + [k for k in gb if k not in ga]:
            ra, rb = ga.get(name, []), gb.get(name, [])
            sample = (ra or rb)[0]
            rows[name] = {
                "shape": sample.get("shape"),
                "cases": sorted({r.get("case") for r in ra + rb}),
                "a": hunt_stats(ra),
                "b": hunt_stats(rb),
                "paired": paired(ra, rb),
            }
        return rows

    by_case = table(lambda r: [r.get("case")])
    by_tag = table(lambda r: r.get("tags") or [r.get("shape")])
    order = list(registry_order())
    by_case = collections.OrderedDict(
        sorted(by_case.items(), key=lambda kv: order.index(kv[0]) if kv[0] in order else len(order))
    )
    return by_case, collections.OrderedDict(sorted(by_tag.items()))


def registry_order():
    try:
        import cases

        return [c.id for c in cases.ALL_CASES]
    except Exception:
        return []


def gen_stats(record):
    if record is None:
        return None
    repeats = record.get("repeats") or []
    values = sorted(r["ms_per_example"] for r in repeats if r.get("ms_per_example") is not None)
    sizes = [r["avg_size"] for r in repeats if r.get("avg_size") is not None]
    out = {
        "outcome": record.get("outcome"),
        "examples": dig(record, "settings", "examples"),
        "n": len(values),
        "values": [r.get("ms_per_example") for r in repeats],
        "best": None,
        "median": None,
        "worst": None,
        "spread": None,
        "avg_size": statistics.fmean(sizes) if sizes else None,
    }
    if values:
        out.update(
            best=values[0],
            median=statistics.median(values),
            worst=values[-1],
            spread=(values[-1] - values[0]) / values[0] if values[0] > 0 else None,
        )
    return out


def gen_table(a, b):
    a_gens = {r.get("case"): r for r in a["records"] if r.get("kind") == "gen"}
    b_gens = {r.get("case"): r for r in b["records"] if r.get("kind") == "gen"}
    order = registry_order()
    names = sorted(set(a_gens) | set(b_gens), key=lambda n: (order.index(n) if n in order else len(order), n))
    rows = collections.OrderedDict()
    for name in names:
        sa, sb = gen_stats(a_gens.get(name)), gen_stats(b_gens.get(name))
        row = {"a": sa, "b": sb, "ratio_best": None, "ratio_median": None,
               "ratio_low": None, "ratio_high": None, "flags": []}
        if sa and sb and sa["n"] and sb["n"] and sb["best"] > 0 and sa["best"] > 0:
            row["ratio_best"] = sa["best"] / sb["best"]
            row["ratio_median"] = sa["median"] / sb["median"]
            row["ratio_low"] = sa["best"] / sb["worst"]
            row["ratio_high"] = sa["worst"] / sb["best"]
            if row["ratio_low"] <= 1.0 <= row["ratio_high"]:
                row["flags"].append("ranges overlap: no difference shown")
            for side, stats in (("A", sa), ("B", sb)):
                if stats["n"] < 3:
                    row["flags"].append(f"noisy: {side} has {stats['n']} repeat(s)")
                elif stats["spread"] is not None and stats["spread"] > NOISY_SPREAD:
                    row["flags"].append(f"noisy: {side} spread {stats['spread']:.0%}")
            if sa["avg_size"] and sb["avg_size"]:
                bigger, smaller = max(sa["avg_size"], sb["avg_size"]), min(sa["avg_size"], sb["avg_size"])
                if smaller > 0 and bigger / smaller - 1 > SIZE_MISMATCH:
                    row["flags"].append("example sizes differ: not like for like")
        for side, stats in (("A", sa), ("B", sb)):
            if stats is None:
                row["flags"].append(f"missing in {side}")
            elif stats["outcome"] != "ok":
                row["flags"].append(f"{side} {stats['outcome']}")
        rows[name] = row
    return rows


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------


def num(value, digits=1):
    if value is None:
        return "-"
    if isinstance(value, float) and not value.is_integer():
        return f"{value:.{digits}f}"
    return str(int(value))


def quart(q):
    if q is None:
        return "-"
    return f"{num(q['q1'])} / {num(q['median'])} / {num(q['q3'])}"


def rate(count, total):
    if not total:
        return "-"
    return f"{count}/{total} ({count / total:.0%})"


def ms(value):
    return "-" if value is None else f"{value:.3f}"


def secs(value):
    return "-" if value is None else f"{value:.4f}"


def pvalue(value):
    if value is None:
        return "-"
    return "<0.001" if value < 0.001 else f"{value:.3f}"


def clip(text, limit=60):
    return text if len(text) <= limit else text[: limit - 3] + "..."


def ratio(value):
    return "-" if value is None else f"{value:.2f}x"


def render_table(headers, rows, markdown):
    rows = [[str(c) for c in row] for row in rows]
    if markdown:
        lines = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
        lines += ["| " + " | ".join(c.replace("|", "\\|") for c in row) + " |" for row in rows]
        return lines
    widths = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h) for i, h in enumerate(headers)]
    lines = ["  ".join(h.ljust(w) for h, w in zip(headers, widths)).rstrip()]
    lines.append("  ".join("-" * w for w in widths))
    lines += ["  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip() for row in rows]
    return lines


def hunt_rows(table, with_shape):
    rows = []
    for name, row in table.items():
        a, b, p = row["a"], row["b"], row["paired"]
        cells = [name]
        if with_shape:
            cells.append(row["shape"] or "-")
        else:
            cells.append(str(len(row["cases"])))
        cells += [
            rate(a["found"], a["n"]),
            rate(b["found"], b["n"]),
            quart(a["found_at"]),
            quart(b["found_at"]),
            quart(a["shrink_calls"]),
            quart(b["shrink_calls"]),
            rate(a["minimal"], a["found"]),
            rate(b["minimal"], b["found"]),
            f"{p['a_wins']} / {p['b_wins']} / {p['ties']}",
            pvalue(p["p_sign"]),
        ]
        rows.append(cells)
    return rows


def render(result, markdown):
    ia, ib = result["a"], result["b"]
    trust = result["trust"]
    h1, h2 = ("# ", "## ") if markdown else ("", "")
    out = []

    def heading(text):
        out.append("")
        out.append(h2 + text)
        if not markdown:
            out.append("=" * len(text))
        out.append("")

    def meaning(ident):
        arm = one(ident["arm"])
        return f"arm {arm}: {ARM_MEANING.get(arm, 'unknown arm')}"

    out.append(h1 + "Bench comparison")
    out.append("")
    bullet = "- " if markdown else ""
    out.append(f"{bullet}A = {meaning(ia)} ({ia['path']})")
    out.append(f"{bullet}B = {meaning(ib)} ({ib['path']})")
    out.append("")
    out.append("Every ratio is A divided by B: above 1.00x, B is the faster one.")
    out.append("Wins are per seed, on total test calls (find plus shrink): fewer calls wins.")

    heading("Trust")
    if not trust["trustworthy"]:
        out.append("NOT TRUSTWORTHY: do not quote numbers from this comparison.")
    elif not trust["timing_trustworthy"]:
        out.append("CALL COUNTS COMPARABLE, TIMINGS NOT TRUSTWORTHY.")
    elif not trust["verified"]:
        out.append("NOT FULLY VERIFIED: nothing contradicts this comparison, but some checks could not be made.")
    else:
        out.append("Every check passed: same versions, pins, machine and settings on both sides.")
    labels = {UNTRUSTED: "NOT TRUSTWORTHY", TIMING: "timings not trustworthy",
              UNVERIFIED: "could not check", NOTE: "note"}
    for severity in (UNTRUSTED, TIMING, UNVERIFIED, NOTE):
        for issue in trust["issues"]:
            if issue["severity"] == severity:
                out.append(f"- {labels[severity]}: {issue['message']}")

    heading("Setup")
    setup = [
        ("arm", one(ia["arm"]), one(ib["arm"])),
        ("engine flags", one(ia["flags"]), one(ib["flags"])),
        ("python", one(ia["python"]), one(ib["python"])),
        ("hypothesis", one(ia["hypothesis"]), one(ib["hypothesis"])),
        ("hegeltest", one(ia["hegeltest"]), one(ib["hegeltest"])),
        ("libhegel", one(ia["libhegel"]), one(ib["libhegel"])),
        ("pin upstream/hypothesis", one(ia["pin_hypothesis"]), one(ib["pin_hypothesis"])),
        ("pin upstream/hegel", one(ia["pin_hegel"]), one(ib["pin_hegel"])),
        ("machine", one(ia["machine"]), one(ib["machine"])),
        ("run id", one(ia["run_id"]), one(ib["run_id"])),
        ("load average, start", ia["loadavg_start"], ib["loadavg_start"]),
        ("load average, end", ia["loadavg_end"], ib["loadavg_end"]),
        ("hunt example budget", one(ia["hunt_max_examples"]), one(ib["hunt_max_examples"])),
        ("hunt phases", one(ia["hunt_phases"]), one(ib["hunt_phases"])),
        ("constants mode", one(ia["constants"]), one(ib["constants"])),
        ("records", ia["records"], ib["records"]),
        ("outcomes", ia["outcomes"], ib["outcomes"]),
    ]
    out += render_table(["", "A", "B"], [[k, "-" if a is None else a, "-" if b is None else b] for k, a, b in setup], markdown)

    hunt_headers = [
        "found A", "found B", "found-at A (q1 / median / q3)", "found-at B",
        "shrink calls A (q1 / median / q3)", "shrink calls B", "minimal A", "minimal B",
        "A wins / B wins / ties", "sign test p",
    ]  # fmt: skip
    by_case, by_tag = result["hunts"]["by_case"], result["hunts"]["by_tag"]
    if by_case:
        heading("Hunts, by case")
        out.append("found: seeds on which the bug was found. found-at: the test call that first failed.")
        out.append("shrink calls: calls after that one, the final replay included. minimal: of the found,")
        out.append("how many ended on the expected minimal example. Quartiles are over the seeds that found it.")
        out.append("")
        out += render_table(["case", "shape"] + hunt_headers, hunt_rows(by_case, True), markdown)

        heading("Hunts, by tag")
        out.append("The same numbers pooled over every case that carries the tag (first column, then the")
        out.append("number of cases). legacy: the four hunts of November. new: added since, none of them")
        out.append("boundary- or duplicate-shaped. const: the case declares constants for the miner.")
        out.append("")
        out += render_table(["tag", "cases"] + hunt_headers, hunt_rows(by_tag, False), markdown)

        heading("Hunts, seconds (medians over the seeds that found it)")
        if not trust["timing_trustworthy"]:
            out.append("See Trust: these timings are not trustworthy.")
            out.append("")
        rows = [
            [name, secs(r["a"]["find_seconds_median"]), secs(r["b"]["find_seconds_median"]),
             secs(r["a"]["shrink_seconds_median"]), secs(r["b"]["shrink_seconds_median"])]
            for name, r in by_case.items()
        ]  # fmt: skip
        out += render_table(["case", "find A", "find B", "shrink A", "shrink B"], rows, markdown)

        heading("Hunts, most common final example")
        rows = []
        for name, r in by_case.items():
            cells = [name]
            for side in ("a", "b"):
                mode = r[side]["final_mode"]
                cells.append("-" if mode is None else f"{clip(mode['repr'])} (x{mode['count']})")
            rows.append(cells)
        out += render_table(["case", "A", "B"], rows, markdown)

    gens = result["generation"]
    if gens:
        heading("Generation, ms per example")
        if not trust["timing_trustworthy"]:
            out.append("See Trust: these timings are not trustworthy.")
            out.append("")
        out.append("best and median are over the repeats of one process; spread is (worst - best) / best.")
        out.append("ratio range runs from A best / B worst to A worst / B best: if it contains 1.00x, the")
        out.append("repeats do not separate the arms. size is the mean len() of an example where it has one.")
        out.append("")
        rows = []
        for name, r in gens.items():
            a, b = r["a"] or {}, r["b"] or {}
            spread_a = "-" if a.get("spread") is None else f"{a['spread']:.0%}"
            spread_b = "-" if b.get("spread") is None else f"{b['spread']:.0%}"
            span = "-" if r["ratio_low"] is None else f"{r['ratio_low']:.2f}x .. {r['ratio_high']:.2f}x"
            rows.append([
                name, num(a.get("examples") or b.get("examples")),
                ms(a.get("best")), ms(a.get("median")), f"{spread_a} of {a.get('n', 0)}",
                ms(b.get("best")), ms(b.get("median")), f"{spread_b} of {b.get('n', 0)}",
                ratio(r["ratio_best"]), ratio(r["ratio_median"]), span,
                num(a.get("avg_size")), num(b.get("avg_size")),
                "; ".join(r["flags"]) or "-",
            ])  # fmt: skip
        out += render_table(
            ["case", "examples", "A best", "A median", "A spread", "B best", "B median", "B spread",
             "ratio (best)", "ratio (median)", "ratio range", "size A", "size B", "flags"],
            rows, markdown,
        )  # fmt: skip
    if not by_case and not gens:
        out.append("")
        out.append("No hunt or generation records to compare.")
    out.append("")
    return "\n".join(out)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------


def compare(path_a, path_b):
    a, b = load(path_a), load(path_b)
    ia, ib = identity(a), identity(b)
    issues = []
    check_side("A", a, ia, issues)
    check_side("B", b, ib, issues)
    check_pair(a, b, ia, ib, issues)
    untrusted = any(i["severity"] == UNTRUSTED for i in issues)
    timing = any(i["severity"] == TIMING for i in issues)
    unverified = any(i["severity"] == UNVERIFIED for i in issues)
    by_case, by_tag = hunt_tables(a, b)
    return {
        "a": ia,
        "b": ib,
        "ratio_direction": "A divided by B",
        "trust": {
            "trustworthy": not untrusted,
            "timing_trustworthy": not untrusted and not timing,
            "verified": not unverified,
            "issues": issues,
        },
        "hunts": {"by_case": by_case, "by_tag": by_tag},
        "generation": gen_table(a, b),
    }


def main(argv=None):
    p = argparse.ArgumentParser(
        description="Compare two arms of the bench. A is the first file, B the second; "
        "ratios are A divided by B.",
        epilog="Exit codes: 0 report written; 2 a file is missing or has no records; "
        "3 with --strict unless every trust check passed.",
    )
    p.add_argument("a", metavar="A.jsonl")
    p.add_argument("b", metavar="B.jsonl")
    fmt = p.add_mutually_exclusive_group()
    fmt.add_argument("--json", action="store_true", help="write the comparison as JSON")
    fmt.add_argument("--md", action="store_true", help="write Markdown (default: plain text)")
    p.add_argument("--out", default=None, metavar="FILE", help="write to FILE instead of stdout")
    p.add_argument("--strict", action="store_true",
                   help="exit 3 unless every check passed (versions, pins, machine, load, settings)")
    args = p.parse_args(argv)

    for path in (args.a, args.b):
        if not os.path.isfile(path):
            print(f"report.py: {path} does not exist", file=sys.stderr)
            return EXIT_INPUT
    result = compare(args.a, args.b)
    for name in ("a", "b"):
        if not result[name]["records"]:
            print(f"report.py: {result[name]['path']} holds no records", file=sys.stderr)
            return EXIT_INPUT

    text = json.dumps(result, indent=2, sort_keys=True) + "\n" if args.json else render(result, args.md)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text)
    else:
        sys.stdout.write(text)
    trust = result["trust"]
    if args.strict and not (trust["timing_trustworthy"] and trust["verified"]):
        return EXIT_UNTRUSTED
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
