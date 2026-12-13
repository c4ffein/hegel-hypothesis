# hypothesis-hegel: see README.md. `just --list` shows every recipe.

set shell := ["bash", "-euo", "pipefail", "-c"]

# Results of a run land in results/<run>/. Arms of one comparison must share
# it: `just run=2026-12-11 suite pristine cover`.
run := env_var_or_default("RUN", "current")

default:
    @just --list

# ---- trees and environments -------------------------------------------------

# Derive the build trees from the pinned submodules plus the tape.
derive *args:
    scripts/derive.sh {{args}}

# Write edits made in a build tree (hypothesis-hegel or hegel) back into the tape.
capture tree *args:
    scripts/capture.sh {{tree}} {{args}}

# Build both environments in release mode (--only pristine|hegel, --clean, --check).
build *args:
    scripts/build-envs.sh {{args}}

# Tape invariants: applies to the pins, stays within ALLOWED_EDITS, submodules clean.
check:
    scripts/check-tape.sh

# Dry run: would the tape still apply to upstream's tip (or to <ref>)? Changes nothing.
bump-check name *ref:
    scripts/bump.sh {{name}} {{ref}} --dry-run

# Move a pin for real and re-derive. Refuses when a build tree has uncaptured edits.
bump name *ref:
    scripts/bump.sh {{name}} {{ref}}

# ---- suites: pristine | control | hegel  x  cover | quality | conjecture | hegel

# Run one suite in one arm. Failing tests are data: exit 0 means the run completed.
suite arm suite *args:
    python3 harness/suites/run.py --arm {{arm}} --suite {{suite}} --out results/{{run}} {{args}}

# Show how two arms differ on a suite.
compare suite a="hegel" b="pristine":
    python3 harness/suites/compare.py results/{{run}}/{{a}}/{{suite}} results/{{run}}/{{b}}/{{suite}}

# The control: our tree with the engine flag off must not differ from pristine.
control suite:
    python3 harness/suites/ratchet.py check --suite {{suite}} --a control --b pristine --results results/{{run}}

# Control plus known differences, against the checked-in baselines. This is what CI runs.
ratchet suite:
    #!/usr/bin/env bash
    set -uo pipefail
    rc=0
    check() { python3 harness/suites/ratchet.py check --suite "{{suite}}" --a "$1" --b "$2" --results "results/{{run}}" || rc=1; }
    if [ "{{suite}}" = hegel ]; then
        # the tape's own tests exist only in our tree
        check hegel control
    else
        check control pristine
        check hegel pristine
    fi
    exit $rc

# Rewrite the baselines for a suite from the current results. Commit with the reason.
baseline suite:
    #!/usr/bin/env bash
    set -euo pipefail
    update() { python3 harness/suites/ratchet.py update --suite "{{suite}}" --a "$1" --b "$2" --results "results/{{run}}"; }
    if [ "{{suite}}" = hegel ]; then
        update hegel control
    else
        update control pristine
        update hegel pristine
    fi

# ---- hunts and speed: pristine | control | hegel | hegel-interactive ----------

# Hunts (50 seeds) and generation speed (5 repeats) for one arm. Idle machine only.
bench arm *args:
    python3 harness/bench/run.py --arm {{arm}} --out results/{{run}} {{args}}

# Compare two bench arms; every ratio is A divided by B.
bench-report a b *args:
    python3 harness/bench/report.py results/{{run}}/bench/{{a}}.jsonl results/{{run}}/bench/{{b}}.jsonl {{args}}

# List the bench cases with their shape tags.
bench-cases:
    python3 harness/bench/cases.py --list
