# AGENTS.md

Read `README.md` first: it explains the derived-tree design, the three arms
and the commands. This file is the short list of things that go wrong.

## Where to edit

- Our code lives in `tape/`, but is edited in the build trees:
  `build/hypothesis-hegel` and `build/hegel`. After editing, run
  `just capture <tree>` and commit the change to `tape/`.
- `upstream/` is two pristine submodules. Do not edit, build or install
  from them. `build/hypothesis-pristine` is the copy to build.
- `build/`, `.venvs/` and `results/` are gitignored and disposable.
  `scripts/derive.sh` refuses to overwrite a build tree holding edits that
  were not captured; `--force` discards them.
- A new edit to an upstream file that the tape did not touch before has to
  be added to `tape/<name>/ALLOWED_EDITS`. Think before doing that: the
  point of the design is that the tape stays small.

## Building and measuring

- Release builds only (`just build`). Never time a debug build.
- Timings of record come from GitHub CI, never from a local machine, which
  shares its host with other work. A local timing may guide a diagnosis
  (where the time goes, an order of magnitude); it is not quoted as a result.
- A timing compares arms that ran in the same job, on the same runner and
  the same pins, as a ratio over several repeats. Arms that ran in different
  jobs ran on different machines: their durations are not comparable.
- Without a per-test timeout a hung test hangs the suite; the harness sets
  one. Keep it.
- After any change to the tape or the pins: `just check`, `just build`, the
  tape's own tests (`just suite hegel hegel`), then the control and the
  ratchet. `git apply` succeeding proves nothing.

## Baselines

- `baselines/*.control-vs-pristine.txt` stay empty. A difference there is a
  bug in the tape, not something to record.
- `baselines/*.hegel-vs-pristine.txt` are the known differences. Shortening
  one is progress; lengthening one needs a reason in the commit message.

## Bumping an upstream

- `just bump-check <hypothesis|hegel>` is a dry run and changes nothing.
- Both upstreams move fast and Hegel changes its C ABI between releases.
  Re-read the upstream's `CONTRIBUTING.md` on every bump.
- Bump one upstream at a time, with the harness green before and after.

## Upstream

Nothing in this repository has been sent to either upstream. Do not open
issues or pull requests there without being asked.
