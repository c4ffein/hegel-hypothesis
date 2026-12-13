# baselines

The known differences between the arms, as checked-in lists. `harness/suites/`
produces and checks them; nothing here is written by hand except the reasons.

An **arm** is one way of running Hypothesis's own test suites:

| arm | virtualenv | tree, under `build/` | `HYPOTHESIS_ENGINE` |
|---|---|---|---|
| `pristine` | `.venvs/pristine` | `hypothesis-pristine` | unset |
| `control` | `.venvs/hegel` | `hypothesis-hegel` | unset |
| `hegel` | `.venvs/hegel` | `hypothesis-hegel` | `hegel` |

A **suite** is `cover`, `quality`, `conjecture` (without `test_hegel_*.py`, so
that it is the same files in both trees), `hegel` (those three files, which
only the hegel tree has), or the name `run.py` gives a path
(`tests/nocover` is `tests-nocover`).

## The files

### `<suite>.<a>-vs-<b>.txt`

One line for every test whose outcome under arm `a` is not its outcome under
arm `b`, sorted by node id. Fields are separated by tab characters:

```
node id <TAB> outcome in a <TAB> outcome in b [<TAB> # reason]
```

The outcomes are pytest's `passed`, `failed`, `error`, `skipped`, `xfailed`
and `xpassed`, plus four of the harness's own: `timeout` (the test's process
was killed at the per-test limit), `crashed` (its process died for another
reason), `notrun` (collected, but the run ended first) and `flaky` (with
`run.py --runs K`, the K runs disagreed). `missing` on one side means that arm
does not have the test at all. Lines starting with `#` are a header that
`update` rewrites; its last line says which pins and tape the list was last
produced from.

Two lists per suite are expected:

- `<suite>.control-vs-pristine.txt` has **no entries**. The control arm is our
  tree with the engine flag unset, and has to behave exactly like upstream.
- `<suite>.hegel-vs-pristine.txt` is the list of what libhegel as the engine
  does differently. This is the file that turns "3925 passed, 71 failed" into
  names.

For suite `hegel`, which the pristine tree does not have, the pair to keep is
`hegel-vs-control`.

### `<suite>.flaky.txt`

Node ids that `compare.py` and `ratchet.py` leave out of every comparison of
that suite, one per line. Blank lines and lines starting with `#` are skipped;
anything after a tab is a comment. The file is optional and written by hand.

## How they are produced

```
python3 harness/suites/run.py --arm pristine --suite cover --out results/NAME
python3 harness/suites/run.py --arm control  --suite cover --out results/NAME
python3 harness/suites/run.py --arm hegel    --suite cover --out results/NAME
python3 harness/suites/ratchet.py update --suite cover --a control --b pristine --results results/NAME
python3 harness/suites/ratchet.py update --suite cover --a hegel   --b pristine --results results/NAME
```

`run.py` writes `results/NAME/<arm>/<suite>/outcomes.json` and `meta.json`
(`results/` is not checked in). `update` rewrites the list from those and keeps
every reason already written against a test that is still listed; it prints the
lines it drops, with their reasons. `check`, with the same arguments, exits 1
unless the differences in the results are exactly the list: a new difference
fails it, a different pair of outcomes fails it, and so does a listed test that
no longer differs. It exits 2 when there is no baseline file yet.

Both refuse results that say nothing about the arms: a run that `meta.json`
marks incomplete, or two runs of different Hypothesis commits or Python
versions.

## The rule for changing them

1. A baseline changes only through `ratchet.py update`, from complete runs of
   both arms at the commit that is being checked in. The change to the list
   goes into the same commit as the change that caused it (an edit to the
   tape, or a moved pin), so that the diff of the list is the measured effect
   of that commit, and the commit message says why the list changed.
2. Every new line in a `hegel-vs-*` list gets a reason in its `#` field before
   it is committed, even if the reason is "not investigated".
3. `control-vs-pristine` stays empty. A difference there means the tape leaks
   into the normal path: fix the tape, do not list the test.
4. A line that disappears because the test now agrees is good news and still
   a deliberate change: run `update`, commit the shorter list.
5. A test goes into `<suite>.flaky.txt` only on evidence: a
   `run.py --runs K`, with K of 3 or more, in which it came out `flaky`. The
   comment on its line says in which arms. A test that is unstable only under
   the hegel engine is a difference between the engines that this file hides
   from the lists, so its comment has to say that. Adding a test here removes
   it from the lists: run `update` in the same commit.
