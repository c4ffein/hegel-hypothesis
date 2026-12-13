#!/usr/bin/env bash
# Check the invariants the tape rests on. Fast, no network, writes nothing.
#
#   - each submodule under upstream/ sits at the commit this repository
#     records for it, with a clean working tree;
#   - every patch in tape/<name>/edits applies to that commit, in name order;
#   - the patches edit only the files listed in tape/<name>/ALLOWED_EDITS
#     (one path per line), so the tape cannot spread into more of upstream's
#     files without that list changing in the same commit;
#   - no file in tape/<name>/files exists upstream at that commit.
#
# Then prints the size of the tape: new files, and changed lines per patch.
#
# The patches are applied to a throwaway index with a throwaway object
# directory, so nothing under upstream/, build/ or tape/ changes.
#
# Usage: scripts/check-tape.sh
#
# Exit: 0 every invariant holds, 1 at least one does not, 2 a submodule is
# missing (git submodule update --init).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"

for arg in "$@"; do
  case "$arg" in
    -h|--help) awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"; exit 0 ;;
    *) echo "error: unknown argument '$arg' (scripts/check-tape.sh takes none)" >&2; exit 2 ;;
  esac
done

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

VIOLATIONS=0
violation() {
  echo "error: $1" >&2
  VIOLATIONS=$((VIOLATIONS + 1))
}

check_one() {
  local name="$1"
  local sub="$ROOT/upstream/$name" tape="$ROOT/tape/$name"
  local recorded pin

  recorded="$(git -C "$ROOT" ls-files --stage -- "upstream/$name" | awk '$1 == "160000" { print $2 }')"
  if [ -z "$recorded" ]; then
    echo "error: tape/$name has no submodule upstream/$name in this repository." >&2
    exit 2
  fi
  # Without its .git the directory would answer for the superproject.
  if [ ! -e "$sub/.git" ]; then
    echo "error: upstream/$name is not checked out; run: git submodule update --init upstream/$name" >&2
    exit 2
  fi
  pin="$(git -C "$sub" rev-parse HEAD)"

  local at="at the recorded commit" tree="clean"
  if [ "$pin" != "$recorded" ]; then
    at="NOT at the recorded commit"
    violation "upstream/$name is at ${pin:0:10} but this repository records ${recorded:0:10} (git submodule update upstream/$name to go back, git add upstream/$name to record it)."
  fi
  if [ -n "$(git -C "$sub" status --porcelain)" ]; then
    tree="DIRTY"
    violation "upstream/$name has a dirty working tree; the submodules are never edited:"
    git -C "$sub" status --short | sed 's/^/         /' >&2
  fi
  echo "upstream/$name  ${pin:0:10}  $at, $tree"

  # New files: none may shadow a file upstream has.
  local nfiles=0 nlines=0 path rel
  if [ -d "$tape/files" ]; then
    while IFS= read -r -d '' path; do
      rel="${path#"$tape/files/"}"
      nfiles=$((nfiles + 1))
      nlines=$((nlines + $(wc -l < "$path")))
      if git -C "$sub" cat-file -e "$pin:$rel" 2>/dev/null; then
        violation "tape/$name/files/$rel also exists in upstream/$name at ${pin:0:10}; an edit to an upstream file belongs in tape/$name/edits."
      fi
    done < <(find "$tape/files" \( -type f -o -type l \) -print0 | sort -z)
  fi
  echo "  files  $nfiles new files, $nlines lines"

  # Edits: each patch applies on top of the ones before it, and stays inside
  # ALLOWED_EDITS.
  local -A allowed=()
  local have_allowed=0 line
  if [ -f "$tape/ALLOWED_EDITS" ]; then
    have_allowed=1
    while IFS= read -r line || [ -n "$line" ]; do
      case "$line" in ''|'#'*) continue ;; esac
      allowed["$line"]=1
    done < "$tape/ALLOWED_EDITS"
  fi

  local index="$TMP/index-$name" objects="$TMP/objects-$name" real_objects
  real_objects="$(git -C "$sub" rev-parse --path-format=absolute --git-path objects)"
  mkdir -p "$objects"
  throwaway_git() {
    GIT_INDEX_FILE="$index" GIT_OBJECT_DIRECTORY="$objects" \
      GIT_ALTERNATE_OBJECT_DIRECTORIES="$real_objects" git -C "$sub" "$@"
  }
  throwaway_git read-tree "$pin"

  local patch base err verdict added deleted pfiles padded pdeleted
  local npatches=0 tfiles=0 tadded=0 tdeleted=0
  for patch in "$tape/edits"/*.patch; do
    [ -e "$patch" ] || continue
    base="$(basename "$patch")"
    npatches=$((npatches + 1))

    if [ "$have_allowed" -eq 0 ] && [ "$npatches" -eq 1 ]; then
      violation "tape/$name/ALLOWED_EDITS is missing; it lists the upstream files the patches may edit, one path per line."
    fi

    verdict="applies"
    if ! err="$(throwaway_git apply --cached --whitespace=nowarn "$patch" 2>&1)"; then
      verdict="DOES NOT APPLY"
      violation "tape/$name/edits/$base does not apply to upstream/$name at ${pin:0:10}:"
      printf '%s\n' "$err" | sed 's/^/         /' >&2
    fi

    pfiles=0 padded=0 pdeleted=0
    while IFS=$'\t' read -r -d '' added deleted rel; do
      pfiles=$((pfiles + 1))
      [ "$added" = "-" ] || padded=$((padded + added))
      [ "$deleted" = "-" ] || pdeleted=$((pdeleted + deleted))
      if [ "$have_allowed" -eq 1 ] && [ -z "${allowed["$rel"]:-}" ]; then
        violation "tape/$name/edits/$base edits $rel, which is not in tape/$name/ALLOWED_EDITS (add the path there if the tape is meant to reach that file)."
      fi
    done < <(git apply --numstat -z "$patch" 2>/dev/null || true)
    tfiles=$((tfiles + pfiles)) tadded=$((tadded + padded)) tdeleted=$((tdeleted + pdeleted))
    printf '  edits  %-28s %2d files  +%-5d -%-5d %5d changed lines  %s\n' \
      "$base" "$pfiles" "$padded" "$pdeleted" "$((padded + pdeleted))" "$verdict"
  done
  if [ "$npatches" -gt 1 ]; then
    printf '  edits  %-28s %2d files  +%-5d -%-5d %5d changed lines\n' \
      "total ($npatches patches)" "$tfiles" "$tadded" "$tdeleted" "$((tadded + tdeleted))"
  fi
}

found=0
for dir in "$ROOT/tape"/*/; do
  [ -d "$dir" ] || continue
  found=1
  check_one "$(basename "$dir")"
done
[ "$found" -eq 1 ] || { echo "error: no tape/<name> directories under $ROOT/tape." >&2; exit 2; }

if [ "$VIOLATIONS" -gt 0 ]; then
  echo "check-tape: $VIOLATIONS violation(s)" >&2
  exit 1
fi
echo "check-tape: ok"
