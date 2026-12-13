#!/usr/bin/env bash
# Build the two Python 3.11 environments the experiment is measured in.
#
#   .venvs/pristine   Hypothesis from build/hypothesis-pristine (the pin, untouched)
#   .venvs/hegel      Hypothesis from build/hypothesis-hegel (the pin + tape) and
#                     Hegel's Python frontend (hegeltest, hegel._native) from
#                     build/hegel/frontends/python
#
# Both are development installs (`maturin develop`): site-packages points at
# the build tree, so a Python edit there is live at once and only a Rust edit
# needs this script again. Both get the same test dependencies: the pinned
# requirements/test.txt of the pristine tree, plus pytest-timeout and maturin.
#
# Every Rust build is a release build, and the script checks that: nothing in
# the environment or in a cargo config file may override the profile, cargo
# has to report the optimized `release` profile, the extension Python loads
# has to be byte-identical to the artifact in <target>/release, and it must
# not contain the checks rustc compiles in only when debug assertions are on.
#
# Usage: scripts/build-envs.sh [--only pristine|hegel] [--clean] [--check]
#
#   --only NAME   build (or clean, or check) just that environment
#   --clean       delete the environment, its cargo target directory and the
#                 extension copied into the build tree, then build from cold
#   --check       build nothing; run only the closing import and profile checks
#
# Run scripts/derive.sh first. Re-running is cheap: uv and cargo each skip
# what is already up to date. Cargo output and the build log go to
# build/target/<tree> (one directory per build tree, see the note at TARGET
# below), temporary files to build/.tmp-envs/.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd -P)"
# shellcheck source=scripts/lib.sh
. "$ROOT/scripts/lib.sh"

PYTHON_VERSION="3.11"
# The two packages the pinned requirements file does not cover. Pinned so
# that the two environments cannot drift apart between runs.
MATURIN_SPEC="${MATURIN_SPEC:-maturin==1.16.0}"
PYTEST_TIMEOUT_SPEC="${PYTEST_TIMEOUT_SPEC:-pytest-timeout==2.4.0}"
TEST_REQUIREMENTS="$ROOT/build/hypothesis-pristine/requirements/test.txt"

VENVS="$ROOT/.venvs"
# One cargo target directory per build tree, outside the trees so that a
# fresh derive keeps the compiled crates. Not one directory for everything
# (tried 2026-12-10, cargo 1.99): cargo keys Hypothesis's crate by name and
# version, not by which tree it lies in, so in a shared directory the second
# Hypothesis tree is reported up to date in 0.02s without its source being
# compiled, and would silently get the other tree's extension the day the
# tape touches hypothesis/rust; and pyo3 rebuilds whenever the interpreter
# path changes, so the two environments would recompile it (10s) on every
# alternation. Hegel and Hypothesis have only ten small crates in common
# (libc, proc-macro2 and the like; their pyo3 versions differ).
TARGET="$ROOT/build/target"
TMP="$ROOT/build/.tmp-envs"

ONLY=""
CLEAN=0
CHECK_ONLY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --only) ONLY="${2:-}"; shift 2 ;;
    --only=*) ONLY="${1#--only=}"; shift ;;
    --clean) CLEAN=1; shift ;;
    --check) CHECK_ONLY=1; shift ;;
    -h|--help) sed -n '2,/^[^#]/{/^#/s/^# \{0,1\}//p}' "$0"; exit 0 ;;
    *) echo "error: unknown argument '$1' (see --help)" >&2; exit 2 ;;
  esac
done
case "$ONLY" in
  "") ENVS=(pristine hegel) ;;
  pristine|hegel) ENVS=("$ONLY") ;;
  *) echo "error: --only takes 'pristine' or 'hegel', not '$ONLY'" >&2; exit 2 ;;
esac

# ---------------------------------------------------------------- reporting

STEP="startup"
START=$SECONDS
step() {
  STEP="$*"
  printf '\n==> [%4ds] %s\n' "$((SECONDS - START))" "$STEP"
}
die() { echo "error: $*" >&2; exit 1; }
trap 'rc=$?; if [ "$rc" -ne 0 ]; then
        printf "\nbuild-envs: FAILED (exit %s) in step: %s\n" "$rc" "$STEP" >&2
      fi' EXIT

# ------------------------------------------------------------------ helpers

# The build trees an environment is built from.
env_trees() {
  case "$1" in
    pristine) echo "hypothesis-pristine" ;;
    hegel) echo "hypothesis-hegel hegel" ;;
  esac
}

# Where the maturin project of a build tree is, and what its cdylib is called.
tree_project() {
  case "$1" in
    hypothesis-pristine|hypothesis-hegel) echo "$ROOT/build/$1/hypothesis" ;;
    hegel) echo "$ROOT/build/hegel/frontends/python" ;;
  esac
}
tree_cdylib() {
  case "$1" in
    hypothesis-pristine|hypothesis-hegel) echo "libhypothesis_native.so" ;;
    hegel) echo "lib_native.so" ;;
  esac
}
tree_module() {
  case "$1" in
    hypothesis-pristine|hypothesis-hegel) echo "hypothesis._native" ;;
    hegel) echo "hegel._native" ;;
  esac
}
tree_dist() {
  case "$1" in
    hypothesis-pristine|hypothesis-hegel) echo "hypothesis" ;;
    hegel) echo "hegeltest" ;;
  esac
}
# The directory maturin copies the built extension into.
tree_extension_dir() {
  case "$1" in
    hypothesis-pristine|hypothesis-hegel) echo "$ROOT/build/$1/hypothesis/src/hypothesis" ;;
    hegel) echo "$ROOT/build/hegel/frontends/python/python/hegel" ;;
  esac
}

check_cargo_config() {
  [ -f "$1" ] || return 0
  if grep -qE '^[[:space:]]*(\[profile|rustflags|opt-level|debug-assertions|overflow-checks)' "$1"; then
    die "$1 sets a build profile or rustc flags; it can change what --release means. Remove that."
  fi
}

preflight() {
  step "preflight"
  local tool tree var
  for tool in uv cargo rustc git sha256sum; do
    command -v "$tool" >/dev/null || die "'$tool' is not on PATH"
  done
  for tree in hypothesis-pristine hypothesis-hegel hegel; do
    [ -d "$ROOT/build/$tree/.git" ] || die "build/$tree is missing; run scripts/derive.sh first"
  done
  [ -f "$TEST_REQUIREMENTS" ] || die "$TEST_REQUIREMENTS is missing"
  # Anything that can turn `--release` into something else is refused rather
  # than discovered later in a timing.
  for var in $(compgen -e | grep -E '^(CARGO_PROFILE_|CARGO_BUILD_RUSTFLAGS$|CARGO_ENCODED_RUSTFLAGS$|RUSTFLAGS$|MATURIN_PEP517_ARGS$)' || true); do
    die "$var is set in the environment; it can change the build profile. Unset it."
  done
  # The same for cargo config files: every one cargo would read for these
  # builds (the project directory upwards, then CARGO_HOME).
  local dir config
  for tree in hypothesis-pristine hypothesis-hegel hegel; do
    dir="$(tree_project "$tree")"
    while :; do
      for config in "$dir/.cargo/config.toml" "$dir/.cargo/config"; do
        check_cargo_config "$config"
      done
      [ "$dir" = "/" ] && break
      dir="$(dirname "$dir")"
    done
  done
  for config in "${CARGO_HOME:-$HOME/.cargo}/config.toml" "${CARGO_HOME:-$HOME/.cargo}/config"; do
    check_cargo_config "$config"
  done
  mkdir -p "$TMP/tmp" "$TARGET"
  echo "uv:     $(uv --version)"
  echo "cargo:  $(cargo --version)"
  echo "rustc:  $(rustc --version)"
  echo "envs:   ${ENVS[*]}"
}

clean_env() {
  local name="$1" tree
  step "$name: clean"
  rm -rf "${VENVS:?}/$name"
  for tree in $(env_trees "$name"); do
    rm -rf "${TARGET:?}/$tree"
    rm -f "$(tree_extension_dir "$tree")"/_native*.so
  done
}

make_venv() {
  local name="$1" venv="$VENVS/$1"
  step "$name: virtualenv (.venvs/$name, Python $PYTHON_VERSION)"
  if [ -x "$venv/bin/python" ] \
    && [ "$("$venv/bin/python" -c 'import sys; print("%d.%d" % sys.version_info[:2])')" = "$PYTHON_VERSION" ]; then
    echo "exists: $("$venv/bin/python" -VV)"
  else
    rm -rf "$venv"
    uv venv --python "$PYTHON_VERSION" "$venv"
  fi
}

install_deps() {
  local name="$1" venv="$VENVS/$1"
  step "$name: test dependencies (requirements/test.txt, pytest-timeout, maturin)"
  uv pip install --python "$venv/bin/python" \
    -r "$TEST_REQUIREMENTS" "$PYTEST_TIMEOUT_SPEC" "$MATURIN_SPEC"
}

packages() {
  uv pip list --python "$VENVS/$1/bin/python" --format freeze 2>/dev/null | sort
}

# maturin develop --release for one build tree into one environment.
build_tree() {
  local name="$1" tree="$2" venv="$VENVS/$1"
  local project dist log before line pkg extras=()
  project="$(tree_project "$tree")"
  dist="$(tree_dist "$tree")"
  log="$TARGET/$tree/maturin-develop.log"
  step "$name: maturin develop --release in build/${project#"$ROOT/build/"}"
  mkdir -p "$TARGET/$tree"
  before="$(tree_hash "$ROOT/build/$tree")"
  packages "$name" > "$TMP/packages-before.txt"
  (
    cd "$project"
    env VIRTUAL_ENV="$venv" PYO3_PYTHON="$venv/bin/python" \
      CARGO_TARGET_DIR="$TARGET/$tree" PATH="$venv/bin:$PATH" \
      "$venv/bin/maturin" develop --release --locked --uv
  ) 2>&1 | tee "$log"

  # The build may only add ignored files (the extension, bytecode). If it
  # touched anything else (a rewritten Cargo.lock, say) derive.sh would later
  # refuse the tree as holding uncaptured edits.
  [ "$(tree_hash "$ROOT/build/$tree")" = "$before" ] \
    || die "the build changed tracked or unignored files in build/$tree (see: git -C build/$tree status)"

  # maturin develop also installs the project's `dev` dependency group when
  # it has one (Hegel's frontend: mypy, ruff, coverage, tzdata and what they
  # pull in) and has no flag to decline. The environments are to hold the
  # same packages, so whatever it added beyond the project itself goes again.
  packages "$name" > "$TMP/packages-after.txt"
  while IFS= read -r line; do
    pkg="${line%%==*}"
    [ "$pkg" = "$dist" ] && continue
    if grep -q "^$pkg==" "$TMP/packages-before.txt"; then
      die "maturin develop changed an installed package: now $line, was $(grep "^$pkg==" "$TMP/packages-before.txt")"
    fi
    extras+=("$pkg")
  done < <(comm -13 "$TMP/packages-before.txt" "$TMP/packages-after.txt")
  if [ ${#extras[@]} -gt 0 ]; then
    echo "removing what maturin develop installed besides $dist: ${extras[*]}"
    uv pip uninstall --python "$venv/bin/python" "${extras[@]}"
  fi
}

# Is the extension this environment loads the release build of this tree?
verify_release() {
  local name="$1" tree="$2" venv="$VENVS/$1"
  local log artifact module loaded
  log="$TARGET/$tree/maturin-develop.log"
  artifact="$TARGET/$tree/release/$(tree_cdylib "$tree")"
  module="$(tree_module "$tree")"

  # 1. cargo's own report from the last build of this tree.
  [ -f "$log" ] || die "$tree: no build log at $log; build it before checking"
  grep -q 'Finished `release` profile \[optimized' "$log" \
    || die "$tree: cargo did not report an optimized release profile (see $log)"

  # 2. the file Python imports is that build's artifact, byte for byte.
  [ -f "$artifact" ] || die "$tree: no release artifact at $artifact"
  loaded="$(cd "$TMP" && "$venv/bin/python" -c "import $module as m; print(m.__file__)")"
  case "$loaded" in
    "$(tree_extension_dir "$tree")"/*) ;;
    *) die "$name: $module loads from $loaded, outside build/$tree" ;;
  esac
  cmp -s "$artifact" "$loaded" \
    || die "$name: $loaded differs from $artifact; the environment holds a stale or non-release extension"

  # 3. no debug assertions compiled in. With them on, rustc instantiates the
  #    standard library's unsafe-precondition checks in every crate it builds,
  #    and their message ends up in the library: 22 times in a dev build of
  #    Hypothesis's extension, 688 times in one of Hegel's, never in a release
  #    build of either (measured 2026-12-10, rustc 1.99).
  if grep -qa 'unsafe precondition(s) violated' "$loaded"; then
    die "$name: $loaded was compiled with debug assertions; it is not a release build"
  fi
  echo "release build verified: $module <- build/target/$tree/release/$(tree_cdylib "$tree")" \
    "($(sha256sum "$loaded" | cut -c1-12), $(du -h "$loaded" | cut -f1))"
}

# Import-level check of one environment: versions, paths, bridge entry points.
check_env() {
  local name="$1" venv="$VENVS/$1" tree
  step "$name: import check"
  [ -x "$venv/bin/python" ] || die ".venvs/$name does not exist; build it first"
  (cd "$TMP" && "$venv/bin/python" - "$name" "$ROOT" <<'PY'
import importlib.metadata as md
import importlib.util
import os
import sys

name, root = sys.argv[1], sys.argv[2]
problems = []


def inside(path, tree):
    return os.path.realpath(path).startswith(os.path.join(root, "build", tree) + os.sep)


if sys.version_info[:2] != (3, 11):
    problems.append(f"interpreter is {sys.version.split()[0]}, not 3.11")
print(f"[{name}] python      {sys.version.split()[0]}  {sys.executable}")

import hypothesis
import hypothesis._native

hyp_tree = "hypothesis-pristine" if name == "pristine" else "hypothesis-hegel"
print(f"[{name}] hypothesis  {hypothesis.__version__}  {hypothesis.__file__}")
print(f"[{name}]   _native   {hypothesis._native.__version__}  {hypothesis._native.__file__}")
for path in (hypothesis.__file__, hypothesis._native.__file__):
    if not inside(path, hyp_tree):
        problems.append(f"{path} is not inside build/{hyp_tree}")
if hypothesis._native.__version__ != hypothesis.__version__:
    problems.append("hypothesis._native and hypothesis disagree on the version")

bridge = importlib.util.find_spec("hypothesis.internal.conjecture.hegel_provider")
if name == "pristine":
    if bridge is not None:
        problems.append("pristine Hypothesis has hegel_provider; this is not the pristine tree")
    if importlib.util.find_spec("hegel") is not None:
        problems.append("hegel is importable in the pristine environment")
    else:
        print(f"[{name}] hegel       not importable (as it must be)")
else:
    if bridge is None:
        problems.append("hypothesis.internal.conjecture.hegel_provider is missing")
    import hegel
    import hegel._native as native

    print(f"[{name}] hegeltest   {md.version('hegeltest')}  {hegel.__file__}")
    print(f"[{name}]   _native   libhegel {native.version()}  {native.__file__}")
    for path in (hegel.__file__, native.__file__):
        if not inside(path, "hegel"):
            problems.append(f"{path} is not inside build/hegel")
    # What hegel_provider.native() and the code behind it need from the bridge.
    required = [
        "CompiledStrategy",
        "TestCase.generate",
        "TestCase.generate_integer_weighted",
        "TestCase.choices_blob",
        "TestCase.from_blob",
        "StringGenerator.text_ranges",
        "Settings.new",
        "Run.start",
    ]
    missing = []
    for dotted in required:
        obj = native
        for part in dotted.split("."):
            obj = getattr(obj, part, None)
            if obj is None:
                missing.append(dotted)
                break
    if missing:
        problems.append("hegel._native lacks bridge entry points: " + ", ".join(missing))
    else:
        print(f"[{name}]   bridge    {', '.join(required)}")
    if bridge is not None:
        from hypothesis.internal.conjecture import hegel_provider

        if hegel_provider.native() is not native:
            problems.append("hegel_provider.native() did not return hegel._native")
        else:
            print(f"[{name}]   bridge    hegel_provider.native() accepts this hegel._native")

tools = ["pytest", "pytest-xdist", "pytest-timeout", "pexpect", "syrupy", "sortedcontainers", "maturin"]
print(f"[{name}] deps        " + "  ".join(f"{t} {md.version(t)}" for t in tools))

if problems:
    for problem in problems:
        print(f"[{name}] PROBLEM: {problem}", file=sys.stderr)
    sys.exit(1)
PY
  )
  for tree in $(env_trees "$name"); do
    verify_release "$name" "$tree"
  done
}

# The two environments must differ in nothing but hegeltest.
check_parity() {
  [ -x "$VENVS/pristine/bin/python" ] && [ -x "$VENVS/hegel/bin/python" ] || return 0
  step "dependency parity between the two environments"
  local name
  for name in pristine hegel; do
    packages "$name" | grep -vE '^(hypothesis|hegeltest)==' > "$TMP/packages-$name.txt"
  done
  if ! diff -u "$TMP/packages-pristine.txt" "$TMP/packages-hegel.txt"; then
    die "the environments hold different dependencies (above: pristine vs hegel)"
  fi
  echo "identical: $(wc -l < "$TMP/packages-pristine.txt") packages ($(cut -d= -f1 "$TMP/packages-pristine.txt" | tr '\n' ' '))"
  for name in pristine hegel; do
    echo "$name adds: $(packages "$name" | grep -E '^(hypothesis|hegeltest)==' | tr '\n' ' ')"
  done
}

# --------------------------------------------------------------------- main

preflight
export TMPDIR="$TMP/tmp"

if [ "$CLEAN" -eq 1 ]; then
  for name in "${ENVS[@]}"; do clean_env "$name"; done
fi

if [ "$CHECK_ONLY" -eq 0 ]; then
  for name in "${ENVS[@]}"; do
    make_venv "$name"
    install_deps "$name"
    for tree in $(env_trees "$name"); do
      build_tree "$name" "$tree"
    done
  done
fi

for name in "${ENVS[@]}"; do
  check_env "$name"
done
check_parity

step "done"
echo "build-envs: OK (${ENVS[*]}) in $((SECONDS - START))s"
