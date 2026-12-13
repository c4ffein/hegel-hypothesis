#!/usr/bin/env python3
"""The case registry of the bench harness.

Two kinds of case:

- generation cases ("gen"): a strategy and a number of examples per run; the
  worker times how long one example takes to generate.
- hunt cases ("hunt"): a strategy, a predicate that says "this input shows the
  bug", and a predicate that says "this is the minimal example we expect a
  good shrinker to end on". The worker counts the test calls needed to find
  the bug and to shrink it.

This file imports only the standard library, so the driver and the report can
load it with any python3. Strategies are built by factories that receive the
`hypothesis.strategies` module from the worker, which runs inside a venv.

History: the three big generation cases and the four `legacy` hunts are ported
from docs/history/bench-big-tests.py (November 2026). The notes criticise
those four hunts as boundary- or duplicate-shaped, which is where libhegel's
bias toward simple values pays. The `new` hunts are deliberately other shapes.

Constants. The Python engine mines integer, float and string literals from
"local" modules and injects them into draws; the libhegel bridge does not.
The worker hides this file (and itself) from that miner, so a literal written
in a predicate below never leaks into generation. What a real project's code
under test would contain as literals is declared per case in `constants`, and
the worker exposes exactly those when run with `--constants visible`.

Run `python3 cases.py --selfcheck` for a standard-library-only consistency
check (every witness shows its bug and passes its minimal predicate), and
`python3 cases.py --list` for the table of cases.
"""

import struct
import sys
import unicodedata

GEN = "gen"
HUNT = "hunt"

# Examples per run, as in the history: 300 for the big cases ("Big tests"),
# 2000 for the small ones ("Speed, round three").
BIG_EXAMPLES = 300
SMALL_EXAMPLES = 2000


class Case:
    """One registered case. `tags` always starts with the shape."""

    def __init__(
        self,
        id,
        kind,
        shape,
        description,
        strategy,
        *,
        origin="new",
        examples=None,
        size=None,
        bug=None,
        minimal=None,
        assume=None,
        constants=(),
        witness=None,
    ):
        self.id = id
        self.kind = kind
        self.shape = shape
        self.description = description
        self.strategy = strategy  # callable: hypothesis.strategies module -> strategy
        self.origin = origin  # "legacy" (November script) or "new"
        self.examples = examples  # gen: examples per run
        self.size = size  # gen: example -> int, or None for scalars
        self.bug = bug  # hunt: example -> bool
        self.minimal = minimal  # hunt: example -> bool
        self.assume = assume  # hunt: optional precondition, example -> bool
        self.constants = tuple(constants)  # hunt: literals of the code under test
        self.witness = witness  # hunt: the expected minimal example, or a thunk
        tags = [shape]
        if kind == HUNT:
            tags.append(origin)
            if self.constants:
                tags.append("const")
        self.tags = tuple(tags)

    def witness_value(self):
        return self.witness() if callable(self.witness) else self.witness


# --------------------------------------------------------------------------
# Shared strategies
# --------------------------------------------------------------------------


def _record(st):
    return st.fixed_dictionaries(
        {
            "id": st.integers(0, 2**31),
            "name": st.text(min_size=1, max_size=12),
            "score": st.floats(0, 100, allow_nan=False),
            "tags": st.lists(st.sampled_from(["a", "b", "c", "d"]), max_size=4),
            "active": st.booleans(),
        }
    )


class Point:
    """Target of `builds` in the tuples / one_of / builds generation case."""

    __slots__ = ("x", "y")

    def __init__(self, x, y):
        self.x = x
        self.y = y


def _record_id(record):
    return record["id"]


# --------------------------------------------------------------------------
# Generation cases
# --------------------------------------------------------------------------

GEN_CASES = [
    Case(
        "gen-records",
        GEN,
        "gen-big",
        "lists of 100-200 records of five fields (int, text, float, tags, bool)",
        lambda st: st.lists(_record(st), min_size=100, max_size=200),
        origin="legacy",
        examples=BIG_EXAMPLES,
        size=len,
    ),
    Case(
        "gen-records-unique",
        GEN,
        "gen-big",
        "the same lists of records, unique by id (opaque root for the interpreter)",
        lambda st: st.lists(_record(st), min_size=100, max_size=200, unique_by=_record_id),
        origin="legacy",
        examples=BIG_EXAMPLES,
        size=len,
    ),
    Case(
        "gen-matrix",
        GEN,
        "gen-big",
        "30x30 matrix of unbounded integers",
        lambda st: st.lists(
            st.lists(st.integers(), min_size=30, max_size=30), min_size=30, max_size=30
        ),
        origin="legacy",
        examples=BIG_EXAMPLES,
        size=len,
    ),
    Case(
        "gen-integers",
        GEN,
        "gen-small",
        "one unbounded integer",
        lambda st: st.integers(),
        origin="legacy",
        examples=SMALL_EXAMPLES,
    ),
    Case(
        "gen-text",
        GEN,
        "gen-small",
        "one text string",
        lambda st: st.text(),
        origin="legacy",
        examples=SMALL_EXAMPLES,
        size=len,
    ),
    Case(
        "gen-int-lists",
        GEN,
        "gen-small",
        "lists of unbounded integers",
        lambda st: st.lists(st.integers()),
        origin="legacy",
        examples=SMALL_EXAMPLES,
        size=len,
    ),
    Case(
        "gen-dicts",
        GEN,
        "gen-small",
        "dictionaries from text to floats",
        lambda st: st.dictionaries(st.text(), st.floats()),
        origin="legacy",
        examples=SMALL_EXAMPLES,
        size=len,
    ),
    Case(
        "gen-tuples",
        GEN,
        "gen-small",
        "a tuple of an integer, a one_of(none, text, booleans) and a builds(Point, int, float)",
        lambda st: st.tuples(
            st.integers(),
            st.one_of(st.none(), st.text(), st.booleans()),
            st.builds(Point, st.integers(), st.floats()),
        ),
        origin="legacy",
        examples=SMALL_EXAMPLES,
    ),
    Case(
        "gen-datetimes",
        GEN,
        "gen-small",
        "one naive datetime",
        lambda st: st.datetimes(),
        origin="legacy",
        examples=SMALL_EXAMPLES,
    ),
]


# --------------------------------------------------------------------------
# Hunt predicates
# --------------------------------------------------------------------------


def _needle_bug(xs):
    return any(a > 990 and len(s) >= 3 for a, s in xs)


def _dup_id_bug(rs):
    return any(
        a["id"] == b["id"] and a["name"] != b["name"]
        for i, a in enumerate(rs)
        for b in rs[i + 1 :]
    )


def _dup_id_minimal(rs):
    return (
        len(rs) == 2
        and rs[0]["id"] == rs[1]["id"] == 0
        and {rs[0]["name"], rs[1]["name"]} == {"0", "1"}
    )


def _dup_id_witness():
    def rec(name):
        return {"id": 0, "name": name, "score": 0.0, "tags": [], "active": False}

    return [rec("0"), rec("1")]


def _nested_sum_bug(xss):
    return sum(map(sum, xss)) > 10**6 and any(len(xs) >= 5 for xs in xss)


def _nested_sum_minimal(xss):
    return len(xss) == 1 and len(xss[0]) == 5 and sum(xss[0]) == 10**6 + 1


def _sorted_run_bug(xs):
    return any(
        xs[i : i + 6] == sorted(xs[i : i + 6]) and len(set(xs[i : i + 6])) == 6
        for i in range(len(xs) - 5)
    )


BAND_LO = 400000
BAND_HI = 401000


def _mid_band_bug(x):
    return BAND_LO <= x < BAND_HI


def _has_mark(s):
    return any(unicodedata.category(c) == "Mn" for c in s)


def _upper_len_bug(s):
    return len(s.upper()) != len(s)


def _triangle_bug(edges):
    succ = {}
    for a, b in edges:
        if a != b:
            succ.setdefault(a, set()).add(b)
    for a, bs in succ.items():
        for b in bs:
            for c in succ.get(b, ()):
                if c != a and a in succ.get(c, ()):
                    return True
    return False


def _triangle_minimal(edges):
    return len(edges) == 3 and sorted(edges) in (
        [(0, 1), (1, 2), (2, 0)],
        [(0, 2), (1, 0), (2, 1)],
    )


def _fork_bug(tree):
    """Some node has two children that each have at least two children."""
    if not isinstance(tree, list):
        return False
    wide = sum(1 for child in tree if isinstance(child, list) and len(child) >= 2)
    return wide >= 2 or any(_fork_bug(child) for child in tree)


def _mod_collision_bug(pair):
    a, b = pair
    return a != b and (a - b) % 97 == 0


def _float32_bug(x):
    return struct.unpack("<f", struct.pack("<f", x))[0] != x


def _cents_bug(cents):
    """Round trip of a price in cents through a float amount, truncating."""
    return int(cents / 100 * 100) != cents


_first_bad_cents = []


def _cents_first_bad():
    if not _first_bad_cents:
        _first_bad_cents.append(next(c for c in range(10**4) if _cents_bug(c)))
    return _first_bad_cents[0]


def _passes_fermat(n):
    return pow(2, n - 1, n) == 1


def _composite(n):
    if n < 4:
        return False
    d = 2
    while d * d <= n:
        if n % d == 0:
            return True
        d += 1
    return False


# --------------------------------------------------------------------------
# Hunt cases
# --------------------------------------------------------------------------

HUNT_CASES = [
    # --- the four of November: boundary- and duplicate-shaped ---------------
    Case(
        "needle-pair",
        HUNT,
        "boundary",
        "a list of (int 0..1000, text) pairs holds a pair with int > 990 and 3+ characters",
        lambda st: st.lists(st.tuples(st.integers(0, 1000), st.text(min_size=1))),
        origin="legacy",
        bug=_needle_bug,
        minimal=lambda xs: xs == [(991, "000")],
        constants=(990, 1000),
        witness=[(991, "000")],
    ),
    Case(
        "dup-id",
        HUNT,
        "duplicate",
        "two records in a list share an id and differ in name",
        lambda st: st.lists(_record(st), min_size=2),
        origin="legacy",
        bug=_dup_id_bug,
        minimal=_dup_id_minimal,
        witness=_dup_id_witness,
    ),
    Case(
        "nested-sum",
        HUNT,
        "boundary",
        "nested integer lists sum past 10**6 and one row has 5+ elements",
        lambda st: st.lists(st.lists(st.integers())),
        origin="legacy",
        bug=_nested_sum_bug,
        minimal=_nested_sum_minimal,
        witness=[[0, 0, 0, 0, 10**6 + 1]],
    ),
    Case(
        "sorted-run",
        HUNT,
        "ordering",
        "a list of ints 0..100 holds a sorted run of 6 distinct values",
        lambda st: st.lists(st.integers(0, 100)),
        origin="legacy",
        bug=_sorted_run_bug,
        minimal=lambda xs: xs == [0, 1, 2, 3, 4, 5],
        constants=(100,),
        witness=[0, 1, 2, 3, 4, 5],
    ),
    # --- new: not boundary- or duplicate-shaped ----------------------------
    Case(
        "mid-band",
        HUNT,
        "middle",
        "an int 0..10**6 falls in the band 400000..400999, far from both ends",
        lambda st: st.integers(0, 10**6),
        bug=_mid_band_bug,
        minimal=lambda x: x == BAND_LO,
        constants=(BAND_LO, BAND_HI),
        witness=BAND_LO,
    ),
    Case(
        "mid-length",
        HUNT,
        "middle",
        "a list of ints has exactly 13 elements (a middle band in size, not in value)",
        lambda st: st.lists(st.integers()),
        bug=lambda xs: len(xs) == 13,
        minimal=lambda xs: xs == [0] * 13,
        witness=[0] * 13,
    ),
    Case(
        "combining-mark",
        HUNT,
        "charclass",
        "a text holds a nonspacing combining mark (category Mn, about 0.2% of code points)",
        lambda st: st.text(),
        bug=_has_mark,
        minimal=lambda s: s == chr(0x300),
        witness=chr(0x300),
    ),
    Case(
        "upper-len",
        HUNT,
        "charclass",
        "a text changes length under upper() (sharp s and about a hundred other characters)",
        lambda st: st.text(),
        bug=_upper_len_bug,
        minimal=lambda s: s == chr(0xDF),
        witness=chr(0xDF),
    ),
    Case(
        "graph-triangle",
        HUNT,
        "structural",
        "a list of directed edges over nodes 0..7 holds a 3-cycle on distinct nodes",
        lambda st: st.lists(st.tuples(st.integers(0, 7), st.integers(0, 7))),
        bug=_triangle_bug,
        minimal=_triangle_minimal,
        witness=[(0, 1), (1, 2), (2, 0)],
    ),
    Case(
        "nested-fork",
        HUNT,
        "structural",
        "a recursive tree of booleans has a node with two children of 2+ children each",
        lambda st: st.recursive(
            st.booleans(), lambda kids: st.lists(kids, max_size=4), max_leaves=20
        ),
        bug=_fork_bug,
        minimal=lambda t: t == [[False, False], [False, False]],
        witness=[[False, False], [False, False]],
    ),
    Case(
        "mod-collision",
        HUNT,
        "relation",
        "two different ints 0..10**4 are congruent modulo 97",
        lambda st: st.tuples(st.integers(0, 10**4), st.integers(0, 10**4)),
        bug=_mod_collision_bug,
        minimal=lambda pair: sorted(pair) == [0, 97],
        witness=(0, 97),
    ),
    Case(
        "float32-roundtrip",
        HUNT,
        "precision",
        "a float 0..2**32 does not survive a round trip through 32 bits",
        lambda st: st.floats(min_value=0.0, max_value=2.0**32),
        bug=_float32_bug,
        minimal=lambda x: x == float(2**24 + 1),
        witness=float(2**24 + 1),
    ),
    Case(
        "cents-trunc",
        HUNT,
        "precision",
        "an int of cents 0..9999 changes under int(cents / 100 * 100)",
        lambda st: st.integers(0, 10**4 - 1),
        bug=_cents_bug,
        minimal=lambda c: c == _cents_first_bad(),
        witness=_cents_first_bad,
    ),
    Case(
        "fermat-gate",
        HUNT,
        "filtered",
        "an odd int 3..10**4 (filter) that passes the base-2 Fermat test (assume) is composite",
        lambda st: st.integers(3, 10**4).filter(lambda n: n % 2 == 1),
        assume=_passes_fermat,
        bug=_composite,
        minimal=lambda n: n == 341,
        witness=341,
    ),
]

ALL_CASES = GEN_CASES + HUNT_CASES
CASES = {case.id: case for case in ALL_CASES}
assert len(CASES) == len(ALL_CASES), "duplicate case id"


def select(ids=None, kind="all"):
    """Cases in registry order, filtered by kind ("gen", "hunt", "all") and,
    when `ids` is given, restricted to those ids. Unknown ids raise ValueError."""
    if kind not in ("all", GEN, HUNT):
        raise ValueError(f"unknown kind {kind!r}")
    if ids:
        unknown = [i for i in ids if i not in CASES]
        if unknown:
            raise ValueError(
                f"unknown case id(s): {', '.join(unknown)}. Known: {', '.join(CASES)}"
            )
    wanted = None if not ids else set(ids)
    return [
        case
        for case in ALL_CASES
        if (kind == "all" or case.kind == kind) and (wanted is None or case.id in wanted)
    ]


def parse_ids(values):
    """Flatten repeated, comma-separated --cases arguments."""
    ids = []
    for value in values or ():
        ids.extend(part for part in value.split(",") if part)
    return ids


def selfcheck():
    """Standard library only: every hunt witness shows its bug, passes the
    precondition and is accepted as minimal. Returns a list of problems."""
    problems = []
    for case in HUNT_CASES:
        try:
            witness = case.witness_value()
            if case.assume is not None and not case.assume(witness):
                problems.append(f"{case.id}: witness fails the precondition")
            if not case.bug(witness):
                problems.append(f"{case.id}: witness does not show the bug")
            if not case.minimal(witness):
                problems.append(f"{case.id}: witness is not accepted as minimal")
        except Exception as e:  # report, do not stop at the first one
            problems.append(f"{case.id}: {type(e).__name__}: {e}")
    return problems


def _main(argv):
    if argv == ["--list"]:
        for case in ALL_CASES:
            print(f"{case.id:20s} {case.kind:5s} {','.join(case.tags):26s} {case.description}")
        return 0
    if argv == ["--selfcheck"]:
        problems = selfcheck()
        for problem in problems:
            print(problem)
        print(f"{len(HUNT_CASES)} hunt cases checked, {len(problems)} problem(s)")
        return 1 if problems else 0
    print("usage: cases.py --list | --selfcheck", file=sys.stderr)
    return 0 if argv in (["-h"], ["--help"]) else 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
