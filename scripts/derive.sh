#!/usr/bin/env bash
# Derive the build trees from the pinned submodules plus the tape.
#
#   build/hypothesis-pristine   upstream Hypothesis at the pin, untouched
#   build/hypothesis-hegel      upstream Hypothesis at the pin + tape/hypothesis
#   build/hegel                 upstream Hegel at the pin + tape/hegel
#
# Each build tree is a local git clone of its submodule, checked out at the
# pinned commit, so `git status` and `git diff` inside it show exactly the
# tape. The submodules themselves are never built in or edited.
#
# Usage: scripts/derive.sh [--force] [hypothesis-pristine|hypothesis-hegel|hegel ...]
#
# A build tree that holds edits not yet captured into the tape
# (scripts/capture.sh) is left alone unless --force is given. Ignored build
# products (target/, compiled extensions) survive a re-derive.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=scripts/lib.sh
. "$ROOT/scripts/lib.sh"

FORCE=0
TREES=()
for arg in "$@"; do
  case "$arg" in
    --force) FORCE=1 ;;
    -h|--help) grep '^# ' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) TREES+=("$arg") ;;
  esac
done
[ ${#TREES[@]} -gt 0 ] || TREES=(hypothesis-pristine hypothesis-hegel hegel)

derive_one() {
  local tree="$1" upstream tape dest pin
  upstream="$(tree_upstream "$tree")"
  tape="$(tree_tape "$tree")"
  dest="$ROOT/build/$tree"
  pin="$(git -C "$ROOT/upstream/$upstream" rev-parse HEAD)"

  if [ -d "$dest/.git" ]; then
    if [ "$FORCE" -eq 0 ] && [ -f "$ROOT/build/.stamp-$tree" ] \
      && [ "$(tree_hash "$dest")" != "$(cat "$ROOT/build/.stamp-$tree")" ]; then
      echo "error: build/$tree has edits that are not in the tape." >&2
      echo "       run scripts/capture.sh $tree first, or pass --force to discard them." >&2
      return 1
    fi
    # Here too: a derive that failed at its checkout leaves a clone behind.
    no_lfs "$dest"
    # HEAD too: a pin sits on the submodule's detached HEAD, which a plain
    # fetch of its branches does not bring along.
    git -C "$dest" fetch -q origin
    git -C "$dest" fetch -q origin HEAD
    git -C "$dest" reset -q --hard
    git -C "$dest" clean -qfd
  else
    mkdir -p "$ROOT/build"
    git clone -q --no-checkout "$ROOT/upstream/$upstream" "$dest"
    no_lfs "$dest"
  fi
  git -C "$dest" checkout -q --detach "$pin"

  if [ -n "$tape" ]; then
    if [ -d "$ROOT/tape/$tape/files" ]; then
      cp -R "$ROOT/tape/$tape/files/." "$dest/"
    fi
    local patch
    for patch in "$ROOT/tape/$tape/edits"/*.patch; do
      [ -e "$patch" ] || continue
      git -C "$dest" apply --whitespace=nowarn "$patch" || {
        echo "error: $(basename "$patch") does not apply to $upstream at ${pin:0:10}" >&2
        return 1
      }
    done
  fi

  tree_hash "$dest" > "$ROOT/build/.stamp-$tree"
  echo "build/$tree: $upstream @ ${pin:0:10}${tape:+ + tape/$tape}"
}

for tree in "${TREES[@]}"; do
  derive_one "$tree"
done
