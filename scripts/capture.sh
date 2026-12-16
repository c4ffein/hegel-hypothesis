#!/usr/bin/env bash
# Capture the edits made in a build tree back into the tape.
#
# Work happens in build/hypothesis-hegel and build/hegel (real checkouts, so
# editors, cargo and pytest all behave). This writes that work back:
#
#   - every untracked, non-ignored file becomes tape/<name>/files/<same path>
#     (the directory is rewritten, so a file deleted in the build tree goes);
#   - the edits to upstream's own files become one patch in
#     tape/<name>/edits/. The other patches there are kept as they are, and
#     the one named by --into (default 90-bridge.patch) receives everything
#     they do not account for. Patches apply in name order and the --into
#     patch has to sort last, so that it is cut on top of all the others.
#
# Usage: scripts/capture.sh <hypothesis-hegel|hegel> [--into NN-name.patch]
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=scripts/lib.sh
. "$ROOT/scripts/lib.sh"

TREE=""
INTO="90-bridge.patch"
while [ $# -gt 0 ]; do
  case "$1" in
    --into) INTO="$2"; shift 2 ;;
    -h|--help) grep '^# ' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) TREE="$1"; shift ;;
  esac
done
[ -n "$TREE" ] || { grep '^# ' "$0" | sed 's/^# \{0,1\}//'; exit 1; }

TAPE="$(tree_tape "$TREE")"
[ -n "$TAPE" ] || { echo "error: build/$TREE is the pristine tree; it has no tape." >&2; exit 1; }
SRC="$ROOT/build/$TREE"
DEST="$ROOT/tape/$TAPE"
[ -d "$SRC/.git" ] || { echo "error: build/$TREE does not exist; run scripts/derive.sh first." >&2; exit 1; }

# New files.
rm -rf "$DEST/files"
mkdir -p "$DEST/files" "$DEST/edits"
git -C "$SRC" ls-files --others --exclude-standard -z \
  | (cd "$SRC" && xargs -0 -r cp --parents -t "$DEST/files")

# Edits to upstream files: the pinned tree with every *other* patch applied is
# the base; what the working tree adds on top of that goes into $INTO.
TMP_INDEX="$(mktemp)"
trap 'rm -f "$TMP_INDEX"' EXIT
export GIT_INDEX_FILE="$TMP_INDEX"
git -C "$SRC" read-tree HEAD
for patch in "$DEST/edits"/*.patch; do
  [ -e "$patch" ] || continue
  [ "$(basename "$patch")" = "$INTO" ] && continue
  git -C "$SRC" apply --cached --whitespace=nowarn "$patch" || {
    echo "error: $(basename "$patch") no longer applies to the pin; fix or remove it first." >&2
    exit 1
  }
done
BASE_TREE="$(git -C "$SRC" write-tree)"
LAST="$(cd "$DEST/edits" && ls -- *.patch 2>/dev/null | sort | tail -1)"
if [ -n "$LAST" ] && [[ "$LAST" > "$INTO" ]]; then
  echo "error: $INTO has to sort after every other patch in tape/$TAPE/edits ($LAST does not)." >&2
  exit 1
fi
unset GIT_INDEX_FILE

git -C "$SRC" diff --full-index "$BASE_TREE" > "$DEST/edits/$INTO"
[ -s "$DEST/edits/$INTO" ] || rm -f "$DEST/edits/$INTO"

tree_hash "$SRC" > "$ROOT/build/.stamp-$TREE"
echo "tape/$TAPE: $(find "$DEST/files" -type f | wc -l) files, edits:"
for patch in "$DEST/edits"/*.patch; do
  [ -e "$patch" ] || continue
  echo "  $(basename "$patch")  $(git apply --numstat "$patch" | awk '{n += $1 + $2} END {print n + 0}') changed lines"
done
