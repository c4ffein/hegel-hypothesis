# Handoff: Hypothesis on libhegel

Start here. Written 2026-12-10 at the end of the session that did the work,
for a reader who has only this repository. `NOTES.md` beside this file is
the full record; read its "Re-cut and review (2026-11-09)" section before
trusting any number in the older sections.

## What this is

An experiment, done for the owner of this repository, on one question:
could Hypothesis (the Python property-based testing library) run on
libhegel, the Rust engine behind the Hegel libraries, instead of porting
its own engine to Rust (HypothesisWorks/hypothesis issue 4740)?

Vocabulary used below and in the notes:

- **libhegel**: the engine, a C-ABI library in `libhegel/` of the
  hegeldev/hegel monorepo. **hegeltest**: Hegel's own Python frontend on
  PyPI; its pyo3 extension is `hegel._native`.
- **The bridge**: Hypothesis's API on top of libhegel, reached through
  `hegel._native`. It has a Hegel half (new libhegel entry points, plus an
  interpreter in the Python frontend that generates a whole strategy's
  value in one call) and a Hypothesis half (a provider, a runner selected
  by `HYPOTHESIS_ENGINE=hegel`, and a compiler from strategies to the
  interpreter's tree). Python only on the Hypothesis side.
- **The lazy diffuse pool**: an unrelated small speed fix to libhegel found
  along the way, cut as its own patch.

Result in one paragraph: it works as an experiment. Both engines agree on
what a choice sequence means, which is tested; Hypothesis's own cover
suite passes 3925 of about 4000 tests under the flag; large structured
inputs generate several times faster; shrinking usually needs more test
calls. It is not a drop-in: no example database, no explain phase,
different flaky and health-check wording, and nothing is upstream.

Nothing here was sent to either upstream by the session. The owner opened
hegeldev/hegel issue 68 himself, about a separate float bug; see below.

How this repository works (patch series under `patches/`, scratch clones
under the gitignored `clones/`) is in `AGENTS.md` and `patches/README.md`.

## Where things are

Branch `claude/hypothesis-rust-issues-prs-yk406t` of c4ffein-work/playground.
**Not `main`**: none of this is merged there, and the branch is 28 commits
behind main, so check it out explicitly.

| path under `patches/` | what | state on 2026-12-10 |
|---|---|---|
| `hegeldev__hegel/2026-11-11-lazy-diffuse-pool/` | one commit, pure speed fix, with `PR.md` (title, body, checklist) and the scratch test behind its numbers | still applies to Hegel main (fad16118, libhegel 0.53.5); not upstream; no PR opened |
| `hegeldev__hegel/2026-11-11-hypothesis-bridge/` | two commits: libhegel entry points, then the strategy interpreter in the Python frontend | no longer applies (base d74a7a73); nothing of it is upstream |
| `HypothesisWorks__hypothesis/2026-11-09-hegel-bridge/` | one Python-only commit, `NOTES.md`, `bench-big-tests.py`, this file | no longer applies to master (6.170.40; base 9ab0be61, 6.170.15) |

Each directory's `manifest.json` has the exact base commit. To get working
trees: clone the target at that base into `clones/`, `git am` the patches.
On playground `main`, `hegeldev__hegel/2026-11-08-float-signed-zero-bounds/`
is a separate finding (hegeldev/hegel issue 68); its fix is upstream now.

## How it was built and checked (what actually worked)

Needs Rust, `uv`, Python 3.11 and 3.13. From a Hegel clone with the bridge
applied:

```
cargo build -p hegeltest-c && cargo test -p hegeltest-c      # build first: the smoke tests dlopen the cdylib
cd libhegel && HEGEL_C_HEADER_WRITE=1 cargo test -p hegeltest-c --test header_drift \
  && ../frontends/rust/scripts/gen-ffi-list.py                # after any C ABI change (script has moved since)
python3 .github/scripts/release.py check main                 # release notes live in <component>/RELEASE/<slug>.md
cd frontends/python && uv sync --group dev && uv run maturin develop --uv --release
uv run ruff format --check python tests scripts examples && uv run ruff check python tests scripts examples
uv run mypy python/hegel
uv run coverage run -m pytest -q tests --ignore=tests/hypothesis_port && uv run coverage report   # gate is 100%
uv run pytest -q tests/hypothesis_port -p no:cacheprovider
```

From a Hypothesis clone with its patch, in a 3.11 virtualenv holding
`maturin pytest pytest-xdist pexpect syrupy shed ruff`:

```
cd hypothesis && maturin develop --release                    # Hypothesis's own extension
(cd <hegel>/frontends/python && VIRTUAL_ENV=<venv> PYO3_PYTHON=<venv>/bin/python maturin develop --release)
python -m pytest tests/conjecture/test_hegel_provider.py tests/conjecture/test_hegel_runner.py tests/conjecture/test_hegel_ir.py
HYPOTHESIS_ENGINE=hegel python -m pytest tests/cover -n 3     # last result: 3925 passed, 71 failed
HYPOTHESIS_ENGINE=hegel python -m pytest tests/quality -n 1   # last result: 248 passed, 24 failed
HYPOTHESIS_ENGINE=hegel python bench-big-tests.py hegel       # and `... python` without the variable
shed --py310-plus <changed files>; ruff check <changed files>
```

`HYPOTHESIS_HEGEL_BATCH=0` turns native generation off for comparison.

## Lessons that cost time

- **Always `--release`.** Every libhegel timing before mid round three came
  from a debug build and was wrong by up to 50x.
- **A patch that applies is not a patch that works.** On the last rebase
  `git apply --check` passed and the code raised at run time. Run the 97
  hegel tests after every rebase.
- **Both upstreams move fast.** Hegel ships several engine releases a month
  with C ABI changes; Hypothesis is optimising `ConjectureData` itself, so
  every speed ratio in the notes is a snapshot.
- **Re-read CONTRIBUTING.md on each rebase.** The release-note location
  changed between two re-cuts and went unnoticed once.
- **Time on an idle machine, best of several runs**, never while a test
  suite is running in the background.
- Without pytest-timeout a hung test hangs the suite: wrap runs in
  `timeout`, use `-v` so the log shows which test is in flight.

## What is not saved anywhere

- The working clones and virtualenvs (rebuild from the patches).
- The generator for the review page, https://claude.ai/artifact/Kujvo53TVM2UmdmRQftzvg.
  The page itself is live and shows the 2026-11-11 state. To refresh it,
  read the artifact, keep its head and styles, re-render `NOTES.md` plus
  the patch files into it.
- The small-test benchmark script of round three (its results are in the
  notes; `bench-big-tests.py` is the one that matters).
- This session could not push to hegeldev/hegel or HypothesisWorks/hypothesis.

## Next steps, in the order I would take them

1. Open the lazy-pool pull request from `PR.md`. It is independent, still
   applies, and needs no design conversation.
2. Open a design issue on hegeldev/hegel for the bridge before rebasing it:
   whether libhegel wants to host a frontend built on another library's
   API, and the shape of the five entry points. Hegel issue 69 (a user
   asking for weighted generators) is a natural hook for the weighted draw.
3. Only if that conversation is positive: rebase both bridge series, and
   run the bridge on a real third-party Hypothesis suite. That is the
   strongest evidence still missing.
4. Smaller known gaps are listed in `NOTES.md` under "What the interpreter
   does not cover yet" and "What a real integration still needs".
