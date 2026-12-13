# Bench: bug hunts and generation speed

Measures Hypothesis on libhegel against Hypothesis on its own Python engine,
on two questions:

- **Hunts**: how many test calls does it take to find a planted bug, how many
  more to shrink it, and does the shrink end on the minimal example?
- **Generation**: how many milliseconds does one example cost?

It replaces `docs/history/bench-big-tests.py`. The notes in
`docs/history/NOTES.md` say what was wrong with that evidence: four
hand-picked bugs, all boundary- or duplicate-shaped, three seeds each, single
timing runs, one table from a debug build. This harness has fourteen hunts
tagged by shape, fifty seeds by default, every timing repeated, and a report
that refuses to call a comparison trustworthy when the two sides differ in
something they should share.

Status: written on 2026-12-10 without being run. See "Not yet verified" at
the end before trusting a first result.

## Running

```
scripts/build-envs.sh --check                       # release builds, verified
python3 harness/bench/run.py --arm pristine --out results/RUN
python3 harness/bench/run.py --arm control  --out results/RUN
python3 harness/bench/run.py --arm hegel    --out results/RUN
python3 harness/bench/run.py --arm hegel-interactive --out results/RUN

python3 harness/bench/report.py results/RUN/bench/pristine.jsonl results/RUN/bench/hegel.jsonl
python3 harness/bench/report.py results/RUN/bench/pristine.jsonl results/RUN/bench/control.jsonl
```

`run.py` and `report.py` use the standard library only and run with any
python3. `run.py` starts `worker.py` with the python of the arm's venv; the
worker imports `hypothesis` and the standard library, nothing else.

| arm | venv | environment | meaning |
|---|---|---|---|
| `pristine` | `.venvs/pristine` | flags unset | upstream Hypothesis at the pin |
| `control` | `.venvs/hegel` | flags unset | the pin plus our changes, Python engine; must equal `pristine` |
| `hegel` | `.venvs/hegel` | `HYPOTHESIS_ENGINE=hegel` | libhegel, whole strategies generated natively |
| `hegel-interactive` | `.venvs/hegel` | the same plus `HYPOTHESIS_HEGEL_BATCH=0` | libhegel, every draw interactive |

Every other `HYPOTHESIS_*` variable, `PYTHONPATH`, `PYTHONHOME`,
`PYTHONSTARTUP` and `VIRTUAL_ENV` are removed from the worker's environment;
`PYTHONHASHSEED=0` and a private `HYPOTHESIS_STORAGE_DIRECTORY` are set.

### run.py

```
run.py --arm ARM[,ARM...] [--cases ID,ID...] [--kind hunt|gen|all]
       [--seeds N | --seed-list S,S,...] [--repeats K] [--max-examples M]
       [--out DIR] [--jobs J]
       [--timeout SEC] [--constants visible|hidden] [--explain]
       [--gen-examples N] [--gen-seed S] [--max-load L] [--venv-root DIR]
       [--run-id ID] [--overwrite] [--list]
```

Defaults: all cases, 50 seeds (0 to 49) per hunt, 5 timed repeats per
generation case, 20000 examples per hunt, 600 seconds per hunt seed and per
generation repeat, one job, `--out results/<UTC timestamp>`.

Files written under `DIR/bench/`:

- `<arm>.jsonl`: one record per (case, seed). Printed on stdout at the end.
- `<arm>.meta.json`: commits of both submodules and of the build trees, the
  build stamps, CPU model, core count, hostname, load average at start and
  end, the settings, the count of each outcome.
- `<arm>.stderr.log`: whatever the workers printed.
- `.work/<arm>/`: scratch (Hypothesis's storage directory, generated files).

It refuses to run an arm whose venv is missing (the message names
`scripts/build-envs.sh`) and refuses to write over an existing `<arm>.jsonl`
unless `--overwrite` is given. Give all arms of one comparison the same
`--out`.

Exit codes: 0 every item produced a usable record; 1 finished, but some
records are errors, timeouts or crashes; 2 usage error, missing venv, or the
venv could not start the worker; 130 interrupted (results so far are kept).

`--jobs J` runs J hunt cases at once. Call counts do not change; seconds do,
and the report says so. Generation cases always run one at a time, after the
hunts. A warning is printed when the 1-minute load average at the start is
above `--max-load` (default 1.0), and the report then marks every timing as
not trustworthy.

### report.py

```
report.py A.jsonl B.jsonl [--md | --json] [--out FILE] [--strict]
```

Plain text by default, Markdown with `--md`, the full comparison as JSON with
`--json` (one format per call). A is the first file, B the second. **Every
ratio is A divided by B**, so above 1.00x B is faster; "A wins" means A needed
fewer test calls on that seed. The report starts by saying which arm is which.

Exit codes: 0 report written; 2 a file is missing or has no records; with
`--strict`, 3 unless every trust check passed.

## What the numbers mean

### Hunts

One record per (case, seed). The test body counts its own calls, so the
numbers mean the same thing under every engine.

| field | meaning |
|---|---|
| `outcome` | `found`, `not_found` (budget spent), `unsatisfiable`, `error` (unexpected exception, with traceback), `timeout`, `crash` (the worker died; written by the driver) |
| `found_at` | the test call that first failed, counting from 1 and counting calls rejected by `assume` |
| `calls` | all test calls of the run |
| `shrink_calls` | `calls - found_at`: everything after the first failure, including the one final replay Hypothesis makes to report the example |
| `find_seconds`, `shrink_seconds` | wall time up to the first failure, and after it |
| `minimal` | the last failing example passes the case's "expected minimal example" predicate |
| `final_repr` | repr of that example, cut at 200 characters |

In the report, per case and per tag:

- **found**: seeds on which the bug was found, of the seeds run. Errors,
  timeouts and crashes count as not found and are listed under Trust.
- **found-at** and **shrink calls**: first quartile / median / third quartile
  over the seeds that found the bug. A case found on few seeds has quartiles
  over few numbers; read the found column first.
- **minimal**: of the seeds that found the bug, how many ended on the expected
  minimal example.
- **A wins / B wins / ties**: per seed, on total calls. Found against not
  found is a win for the one that found it; neither found is a tie; errors,
  timeouts and crashes on either side leave the seed out. The same seed
  number gives the two engines unrelated random streams, so the pairing
  matches budgets, not inputs.
- **sign test p**: two-sided exact binomial on wins against losses. It says
  whether the win count could be chance; it does not say how big the
  difference is.
- **by tag**: the same numbers pooled over the cases with that tag. Tags are
  the shape, `legacy` (the four hunts of November) or `new`, and `const`
  (the case declares constants, see below).
- **most common final example**: the check on the minimal predicates
  themselves. If both arms end on the same example and `minimal` is 0%, the
  predicate is wrong, not the shrinkers.

### Generation

One record per case, holding every repeat: `calls`, `seconds`, `cpu_seconds`,
`ms_per_example`, `avg_size` (mean `len()` of an example, where it has one).
One process per case: an untimed warm-up of 20 examples (recorded as
`warmup`), then K timed runs with the same seed, so the repeats generate the
same examples and differ by noise only.

In the report: **best** and **median** ms per example for each arm, the
**spread** `(worst - best) / best` over its repeats, the ratio of the bests
and of the medians, and the **ratio range** from `A best / B worst` to
`A worst / B best`. If that range contains 1.00x the repeats do not separate
the arms. A row is flagged noisy when an arm's spread is above 10% or it has
fewer than three repeats, and flagged "example sizes differ" when the mean
sizes are more than 10% apart: the two engines draw different examples from
the same seed, and ms per example then compares different work.

### Trust

The report marks the comparison **not trustworthy** when, within a file or
between the two: Python, Hypothesis, hegeltest or libhegel versions differ;
the pins of `upstream/hypothesis` or `upstream/hegel` or the build stamps
differ; `cases.py` or `worker.py` changed between the runs; hunt budgets,
phases or constants mode differ; an arm's recorded environment is not the
one that arm should have; `HYPOTHESIS_ENGINE=hegel` was set but the binding
never loaded (or the reverse); the Python engine's constant miner did not see
what the harness intended.

It marks **timings not trustworthy** (call counts stand) when the machines
differ, the load average was high at the start or the end, or hunts ran in
parallel. It lists as **could not check** anything it had no data for, such
as a file produced by running `worker.py` by hand.

`pristine` against `control` should show every seed as a tie and identical
quartiles. Anything else means our changes alter the Python engine, or the
harness leaks.

## Cases

`python3 harness/bench/run.py --list` prints this table from the registry.

Generation (shape `gen-big`: 300 examples per run; `gen-small`: 2000):
`gen-records`, `gen-records-unique`, `gen-matrix` (big, from the November
script); `gen-integers`, `gen-text`, `gen-int-lists`, `gen-dicts`,
`gen-tuples`, `gen-datetimes` (small, the list of "Speed, round three"; that
script was not kept, so the strategies are reconstructions).

Hunts:

| id | shape | origin | the bug |
|---|---|---|---|
| `needle-pair` | boundary | legacy | a pair with int > 990 and a 3-character text, in a list of pairs |
| `dup-id` | duplicate | legacy | two records with the same id and different names |
| `nested-sum` | boundary | legacy | nested lists summing past 10**6 with a row of 5 |
| `sorted-run` | ordering | legacy | a sorted run of 6 distinct values in a list of 0..100 |
| `mid-band` | middle | new | an int of 0..10**6 inside 400000..400999 |
| `mid-length` | middle | new | a list with exactly 13 elements |
| `combining-mark` | charclass | new | a text holding a nonspacing mark (category Mn) |
| `upper-len` | charclass | new | a text whose length changes under `upper()` |
| `graph-triangle` | structural | new | a directed 3-cycle in a list of edges over 8 nodes |
| `nested-fork` | structural | new | a recursive tree with a node whose two children have 2+ children each |
| `mod-collision` | relation | new | two different ints congruent modulo 97 |
| `float32-roundtrip` | precision | new | a float that does not survive 32 bits |
| `cents-trunc` | precision | new | cents that change under `int(c / 100 * 100)` |
| `fermat-gate` | filtered | new | behind a filter (odd) and an `assume` (passes the base-2 Fermat test): a composite |

`python3 harness/bench/cases.py --selfcheck` checks, with the standard
library only, that every case's expected minimal example shows its bug and
passes its own minimal predicate.

Adding a case: one `Case(...)` in `cases.py`. Keep ids stable; results are
keyed by them. Changing `cases.py` or `worker.py` changes the digest in every
record, and the report will not compare files across that change.

## Choices that change the numbers

- **No explain phase.** Hunts run with phases generate, target, shrink. Only
  the Python engine has an explain phase; it makes extra test calls after the
  shrink and turns on branch tracing. November's script left it on, which
  inflated the Python engine's shrink calls. `--explain` restores it.
- **Constants.** The Python engine reads integer, float and string literals
  out of local source files and injects them into draws; the libhegel bridge
  does not. A literal in a predicate would therefore help one arm only, and
  which literals happen to be in `cases.py` would decide the result. So the
  worker hides `cases.py` and itself from the miner, and each case declares
  the literals a real implementation of its bug would contain (`needle-pair`:
  990, 1000; `sorted-run`: 100; `mid-band`: 400000, 401000; the others none).
  With `--constants visible` (the default) the worker puts exactly those in a
  generated module the miner reads: the engines as shipped. With `--constants
  hidden` the miner sees nothing: search bias alone. Run both before saying
  why an arm wins the `const` cases.
- **One process per case.** State cannot leak between cases; the first seed
  of each process pays the cold start (`nth_in_process` is 0), which fifty
  seeds dilute in the medians.
- **Time limits.** A (case, seed) over `--timeout` becomes a `timeout` record
  and the worker restarts for the remaining seeds. The limit is raised inside
  the worker; if the worker cannot be interrupted (a loop in native code) the
  driver kills it after the limit plus a grace period, and a worker that dies
  leaves a `crash` record for the item it was on.
- **The same seed is not the same input.** `@seed(n)` seeds each engine's own
  generator.

## Measurement rules

From the history, each one learned by getting it wrong:

1. **Release builds only.** Every libhegel time before the middle of round
   three came from a debug build and was wrong by up to tenfold.
   `scripts/build-envs.sh` verifies the build profile; run its `--check`
   before timing. The harness cannot see the profile itself; it records the
   path and size of the loaded extension modules in each record.
2. **Idle machine.** Never time while a suite or a build is running. The
   driver warns and the report distrusts timings when the load average is
   high. Keep `--jobs 1` for anything whose seconds you will quote.
3. **Best of several, and show the spread.** One timing run is an anecdote.
   Quote the best or the median with the ratio range next to it.
4. **Many seeds.** Three seeds per bug showed a bias, not a rate. Quote found
   rates and quartiles over the fifty, and the breakdown by shape.
5. **Do not compare across machines, pins or versions.** Both upstreams move
   fast and the Python engine is itself being optimised: a ratio is a
   snapshot of two pins on one machine. Rerun both arms; never set a new run
   against an old number.
6. **Call counts and seconds answer different questions.** On a test whose
   body takes milliseconds the calls decide; the engine's own time matters
   only for large examples.

## Not yet verified

Nothing here has run against a real environment. `report.py` was exercised on
fabricated records only; `worker.py` and the case-running part of `run.py`
were compiled and never executed. On the first real run, check:

- `python3 harness/bench/cases.py --selfcheck` passes.
- A smoke run (`--seeds 2 --repeats 2 --gen-examples 50`) produces no `error`
  records, and `pristine` against `control` is all ties.
- Under Trust, nothing about constants or about the engine flag.
- "Most common final example" matches each case's expected minimum in at
  least one arm; where it does not, the minimal predicate of that case was
  derived by reasoning and may be wrong.
- Found rates: a new hunt that is found on the first calls by both arms, or
  on no seed by either, tells nothing and needs retuning. The difficulty of
  the new cases was estimated, not measured.
