# hypothesis-hegel

Hypothesis, with libhegel inside, measured against Hypothesis.

This is an evidence repository, not a product. It answers one question:
can [Hypothesis](https://github.com/HypothesisWorks/hypothesis) run on
[libhegel](https://github.com/hegeldev/hegel), the Rust engine behind the
Hegel libraries, instead of its own Python engine, and what does that cost
or buy? (Background: HypothesisWorks/hypothesis issue 4740.)

**Status: v0. Everything is built; nothing here has been tested in this
repository yet.** Both environments compile in release mode and import.
No suite, benchmark or tape test has been run, and the harness under
`harness/` has only seen fabricated data: its pytest plugin has never been
loaded by a real pytest, and the bench worker has never run a case. Expect
the first real runs to shake out bugs in the harness before they say
anything about the engines. The pass counts and speed figures in
`docs/history/` are from November, on these same pins, and have not been
reproduced here. The baselines under `baselines/` do not exist until the
suites are first run.

The tape does not apply to today's upstream tips (`just bump-check`
reports where); v0 stays on the November pins until the harness is green.

## How it is put together

Nothing upstream is hand-maintained. The modified trees are derived:

```
upstream/hypothesis   submodule, pristine, pinned     (6.170.15, 9ab0be61)
upstream/hegel        submodule, pristine, pinned     (libhegel 0.51, d74a7a73)
tape/<name>/files/    our new files, at the path they take upstream
tape/<name>/edits/    our edits to upstream's own files, as small patches
        |
        |  scripts/derive.sh
        v
build/hypothesis-pristine   the pin, untouched
build/hypothesis-hegel      the pin + tape/hypothesis
build/hegel                 the pin + tape/hegel
        |
        |  scripts/build-envs.sh   (release builds only)
        v
.venvs/pristine   Hypothesis from build/hypothesis-pristine
.venvs/hegel      Hypothesis from build/hypothesis-hegel + the hegel binding from build/hegel
```

The tape is small on the Hypothesis side: three new modules under
`internal/conjecture/` (`hegel_provider.py`, `hegel_runner.py`,
`hegel_ir.py`), three test files, and about 90 changed lines in existing
files. The Hegel side adds five libhegel entry points and a strategy
interpreter to the Python binding, plus one independent speed fix
(`20-lazy-diffuse-pool.patch`) that can be dropped when it lands upstream.

Work happens in the build trees, which are real git checkouts of the pin,
so `git diff` inside one shows exactly the tape. `scripts/capture.sh`
writes edits made there back into the tape.

## The three arms

Every comparison is between two of these:

| arm | environment | engine flag | meaning |
|---|---|---|---|
| `pristine` | `.venvs/pristine` | unset | upstream Hypothesis, the reference |
| `control` | `.venvs/hegel` | unset | our tree with the tape switched off; must equal `pristine` |
| `hegel` | `.venvs/hegel` | `HYPOTHESIS_ENGINE=hegel` | libhegel owns generation, shrinking and the run loop |

`HYPOTHESIS_HEGEL_BATCH=0` additionally makes the `hegel` arm draw one
primitive at a time instead of generating whole strategies natively.

Two packages named `hypothesis` cannot share a process, so `pristine` is
compared with the others by running each in its own environment and
comparing recorded results. `control` and `hegel` share a tree.

## What gets measured

1. **Control**: `control` against `pristine` on Hypothesis's own suites.
   The expected difference is none.
2. **Outcome ratchet**: `hegel` against `pristine` on the same suites. The
   tests that differ are a checked-in list; CI fails when the list changes
   in either direction.
3. **Replay equivalence**: the tape's own tests
   (`tests/conjecture/test_hegel_*.py`), which check in one process that
   both engines agree on what a choice sequence means.
4. **Hunts**: many seeds per bug, across bug shapes, counting the calls to
   find and to shrink.
5. **Speed**: generation cost per example, repeated, on release builds.

What cannot be compared: generated values seed for seed. The two engines
draw from different distributions on purpose.

## Commands

Needs git, Rust, `uv` and `just`.

```
git submodule update --init
just derive                     # build trees from pins + tape
just build                      # both environments, release mode
just check                      # tape invariants: applies, stays within its allowed files

just suite pristine cover       # run one suite in one arm (also: control, hegel)
just baseline cover             # first time only: write the baselines from the results
just control cover              # control vs pristine must not differ
just ratchet cover              # control, plus hegel vs pristine against the baseline
just compare cover              # show the differences themselves

just bench pristine             # hunts (50 seeds) and speed (5 repeats) for one arm
just bench hegel
just bench-report hegel pristine

just capture hypothesis-hegel   # write build-tree edits back into the tape
just bump-check hypothesis      # would the tape still apply to upstream's tip?
```

Results land in `results/current/`; set `RUN=<name>` to keep runs apart. The
arms of one comparison have to share a run.

`just --list` shows everything with its arguments.

## Rules

- Never edit or build inside `upstream/`. Never edit `tape/` by hand: edit
  the build tree, then capture.
- Release builds only. Every wrong timing in the history came from a debug
  build.
- A patch that applies is not a patch that works. After a bump, the suites
  decide, not `git apply`.
- A baseline changes only in a commit that says why.

## History

`docs/history/` holds the record of the four rounds of the experiment this
repository was built from (`NOTES.md`, and `HANDOFF.md` as the short way
in), the original benchmark script, and the write-up for sending the pool
fix upstream (`PR.md`).

## Licences

Hypothesis is MPL-2.0 and libhegel is MIT; the files under `tape/` that
modify or extend either carry that project's licence.
