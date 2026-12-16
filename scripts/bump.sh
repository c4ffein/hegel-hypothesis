#!/usr/bin/env bash
# Move an upstream pin to a newer commit or, with --dry-run, measure what
# that move would break without making it.
#
# The report, for old pin -> new ref:
#
#   - how many upstream commits lie between them, and the version change;
#   - for each patch in tape/<name>/edits, in name order: applies cleanly,
#     applies with offsets, or fails, and for a failure which files and hunks;
#   - collisions: files in tape/<name>/files that upstream now has as well;
#   - what moved under us: the upstream commits in the range that touched a
#     file the patches edit;
#   - changes in the range to the files that set upstream's contribution and
#     build rules (CONTRIBUTING*, AGENTS.md, pyproject.toml, Cargo.toml,
#     justfile, the release tooling), and whether the places our release
#     notes sit in are still the places upstream puts its own.
#
# Usage: scripts/bump.sh <hypothesis|hegel> [<ref>] [--dry-run] [--json]
#
#   <ref>       a branch, tag or commit of the upstream repository. Default:
#               the tip of its default branch. Fetched from the upstream URL;
#               a commit id that is already here is used without the network.
#   --dry-run   report only. Nothing under upstream/, build/<tree> or tape/
#               changes: the work happens in a scratch clone under
#               build/.tmp-bump/, which is removed afterwards.
#   --json      print the report as one JSON object instead of text.
#
# Without --dry-run the same report is printed first. Then, unless a build
# tree holds edits that are not in the tape (in which case nothing is
# touched), upstream/<name> is checked out at the new commit and
# scripts/derive.sh is run for the trees cut from it. Nothing is staged or
# committed: `git submodule update upstream/<name>` puts the old pin back.
#
# A patch that applies is not a patch that works. After a bump, build and
# run the suites before trusting anything.
#
# Exit: 0 the tape applies (offsets allowed) and nothing collides;
#       1 a patch fails, a file collides, or derive.sh failed;
#       2 usage or environment error (arguments, network, uncaptured edits).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=scripts/lib.sh
. "$ROOT/scripts/lib.sh"

# The comment block at the top of this file, and no comment after it.
usage() { awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"; }
die() { echo "error: $*" >&2; exit 2; }

NAME=""
REF=""
DRY=0
JSON=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY=1 ;;
    --json) JSON=1 ;;
    -h|--help) usage; exit 0 ;;
    -*) die "unknown option '$arg' (see --help)" ;;
    *)
      if [ -z "$NAME" ]; then NAME="$arg"
      elif [ -z "$REF" ]; then REF="$arg"
      else die "unexpected argument '$arg' (see --help)"
      fi ;;
  esac
done
case "$NAME" in
  hypothesis|hegel) ;;
  "") usage >&2; exit 2 ;;
  *) die "unknown upstream '$NAME' (hypothesis, hegel)" ;;
esac

ALL_TREES=(hypothesis-pristine hypothesis-hegel hegel)
TREES=()
for tree in "${ALL_TREES[@]}"; do
  if [ "$(tree_upstream "$tree")" = "$NAME" ]; then TREES+=("$tree"); fi
done

SUB="$ROOT/upstream/$NAME"
TAPE="$ROOT/tape/$NAME"
# Without its .git the directory would answer for the superproject.
[ -e "$SUB/.git" ] || die "upstream/$NAME is not checked out; run: git submodule update --init upstream/$NAME"
OLD="$(git -C "$SUB" rev-parse HEAD)"
URL="$(git -C "$SUB" config --get remote.origin.url || true)"
[ -n "$URL" ] || URL="$(git -C "$ROOT" config -f .gitmodules --get "submodule.upstream/$NAME.url" || true)"
[ -n "$URL" ] || die "upstream/$NAME has no remote URL."

# Progress goes to stderr, so that stdout is the report and nothing else.
progress() { echo "bump: $*" >&2; }

# ------------------------------------------------- refusals (real run only)

if [ "$DRY" -eq 0 ]; then
  refuse=0
  for tree in "${ALL_TREES[@]}"; do
    # The same test derive.sh makes before it overwrites a build tree.
    if [ -d "$ROOT/build/$tree/.git" ] && [ -f "$ROOT/build/.stamp-$tree" ] \
      && [ "$(tree_hash "$ROOT/build/$tree")" != "$(cat "$ROOT/build/.stamp-$tree")" ]; then
      echo "error: build/$tree has edits that are not in the tape." >&2
      echo "       run scripts/capture.sh $tree first (or scripts/derive.sh --force $tree to discard them)." >&2
      refuse=1
    fi
  done
  if [ -n "$(git -C "$SUB" status --porcelain)" ]; then
    echo "error: upstream/$NAME has a dirty working tree; the submodules are never edited." >&2
    refuse=1
  fi
  [ "$refuse" -eq 0 ] || { echo "error: nothing was changed." >&2; exit 2; }
fi

# ------------------------------------------------------------ scratch clone

TMPROOT="$ROOT/build/.tmp-bump"
WORK="$TMPROOT/$NAME.$$"
MADE_BUILD=0
[ -d "$ROOT/build" ] || MADE_BUILD=1
cleanup() {
  rm -rf "$WORK"
  rmdir "$TMPROOT" 2>/dev/null || true
  if [ "$MADE_BUILD" -eq 1 ]; then rmdir "$ROOT/build" 2>/dev/null || true; fi
}
trap cleanup EXIT
mkdir -p "$TMPROOT"
# (init.defaultBranch only silences the hint git prints when it clones a
# repository whose HEAD is detached, as a submodule's is.)
git -c init.defaultBranch=scratch clone -q --no-checkout "$SUB" "$WORK"
no_lfs "$WORK"

REF_LABEL="$REF"
if [ -z "$REF" ]; then
  REF="$(git ls-remote --symref "$URL" HEAD 2>/dev/null | awk '$1 == "ref:" { print $2; exit }' || true)"
  [ -n "$REF" ] || die "cannot read the default branch of $URL (no network?)."
  REF_LABEL="${REF#refs/heads/}"
fi
if [[ "$REF" =~ ^[0-9a-f]{7,40}$ ]] && NEW="$(git -C "$WORK" rev-parse -q --verify "$REF^{commit}" 2>/dev/null)"; then
  progress "$REF is already in upstream/$NAME; not fetching"
else
  progress "fetching $REF_LABEL from $URL"
  git -C "$WORK" fetch -q --no-tags "$URL" "$REF" \
    || die "cannot fetch '$REF_LABEL' from $URL (no network, or no such ref)."
  NEW="$(git -C "$WORK" rev-parse 'FETCH_HEAD^{commit}')"
fi
SHALLOW="$(git -C "$WORK" rev-parse --is-shallow-repository)"

# ------------------------------------------------------------------ helpers

TXT=""
say() { TXT+="$*"$'\n'; }

# json_str <string>: sets JS to the string as a JSON string literal.
json_str() {
  local LC_ALL=C s="$1"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  s="${s//$'\t'/\\t}"
  s="${s//$'\n'/\\n}"
  s="${s//$'\r'/\\r}"
  s="${s//[$'\001'-$'\037']/}"
  JS="\"$s\""
}

# join_json <item>...: sets JS to the items as a JSON array.
join_json() {
  local IFS=,
  JS="[$*]"
}

# The [package] version of a Cargo.toml at a commit; empty if there is none.
cargo_version() {
  git -C "$WORK" show "$1:$2" 2>/dev/null | awk '
    /^\[/ { section = $0 }
    section == "[package]" && /^version[ \t]*=/ { gsub(/[" \t]/, ""); sub(/^version=/, ""); print; exit }
  ' || true
}

# version_at <commit>: sets VERSION and VERSION_FROM (both empty if unknown).
version_at() {
  VERSION="" VERSION_FROM=""
  case "$NAME" in
    hypothesis)
      # Older trees spell the version out in version.py; at the present pin
      # version.py reads it from the native extension, whose crate has it.
      VERSION_FROM="hypothesis/src/hypothesis/version.py"
      VERSION="$(git -C "$WORK" show "$1:$VERSION_FROM" 2>/dev/null \
        | sed -n 's/^__version_info__ *= *(\([0-9]*\), *\([0-9]*\), *\([0-9]*\)).*/\1.\2.\3/p' | head -n 1 || true)"
      if [ -z "$VERSION" ]; then
        VERSION_FROM="hypothesis/rust/Cargo.toml"
        VERSION="$(cargo_version "$1" "$VERSION_FROM")"
      fi ;;
    hegel)
      VERSION_FROM="libhegel/Cargo.toml"
      VERSION="$(cargo_version "$1" "$VERSION_FROM")" ;;
  esac
  [ -n "$VERSION" ] || VERSION_FROM=""
}

# ---------------------------------------------------------- range, versions

AHEAD="$(git -C "$WORK" rev-list --count "$OLD..$NEW")"
BEHIND="$(git -C "$WORK" rev-list --count "$NEW..$OLD")"
version_at "$OLD"; OLD_VERSION="$VERSION"
version_at "$NEW"; NEW_VERSION="$VERSION" NEW_VERSION_FROM="$VERSION_FROM"

mode="bump"
[ "$DRY" -eq 0 ] || mode="bump --dry-run"
if [[ "$REF_LABEL" =~ ^[0-9a-f]{7,40}$ ]]; then
  say "$mode $NAME: ${OLD:0:10} -> ${NEW:0:10}"
else
  say "$mode $NAME: ${OLD:0:10} -> ${NEW:0:10} ($REF_LABEL)"
fi
say "  upstream   $URL"
if [ "$OLD" = "$NEW" ]; then
  say "  commits    0: the pin is already at this commit"
else
  say "  commits    $AHEAD upstream commits in ${OLD:0:10}..${NEW:0:10}"
fi
if [ "$BEHIND" -gt 0 ]; then
  say "             NOT a descendant of the pin: $BEHIND commits of the pin's history are not in the new ref"
fi
if [ "$SHALLOW" = "true" ]; then
  say "             upstream/$NAME is a shallow clone: commit counts and logs below may be incomplete"
fi
if [ -n "$OLD_VERSION" ] && [ -n "$NEW_VERSION" ]; then
  if [ "$OLD_VERSION" = "$NEW_VERSION" ]; then
    say "  version    $OLD_VERSION, unchanged ($NEW_VERSION_FROM)"
  else
    say "  version    $OLD_VERSION -> $NEW_VERSION ($NEW_VERSION_FROM)"
  fi
else
  say "  version    not detectable (${OLD_VERSION:-?} -> ${NEW_VERSION:-?})"
fi

# ------------------------------------------------------------------ patches

# Upstream's renames over the range, to say where a vanished file went.
RENAMES=""
renamed_to() {
  if [ -z "$RENAMES" ]; then
    RENAMES="$(git -C "$WORK" diff --name-status -M --diff-filter=R "$OLD" "$NEW" 2>/dev/null || true)"$'\n'
  fi
  awk -F'\t' -v old="$1" '$2 == old { print $3; exit }' <<< "$RENAMES"
}

EDITED=()
declare -A EDITED_SEEN=()
PATCH_JSON=()
N_PATCHES=0
N_FAILED=0
N_OFFSET=0
FIRST_FAILED=""
FIRST_FAILED_AT=0

# Apply one patch to the scratch checkout the way derive.sh would, except
# that hunks that do not fit are set aside (--reject) so that every one of
# them gets reported, and read git's account of it.
analyse_patch() {
  local patch="$1" base out rc=0 line cur="" skipping=0 f
  base="$(basename "$patch")"
  local -a order=() errors=()
  local -A fstatus=() foffsets=() frejected=() fhunks=()

  out="$(LC_ALL=C git -C "$WORK" apply --reject -v --whitespace=nowarn "$patch" 2>&1)" || rc=$?
  while IFS= read -r line; do
    if [ "$skipping" -eq 1 ]; then
      # The lines git was looking for, quoted after "while searching for:".
      if [[ "$line" == "error: patch failed: "* ]]; then skipping=0; fi
      continue
    fi
    if [[ "$line" =~ ^Checking\ patch\ (.+)\.\.\.$ ]]; then
      cur="${BASH_REMATCH[1]}"
      order+=("$cur")
      fstatus["$cur"]=clean
    elif [[ "$line" =~ ^Hunk\ \#([0-9]+)\ succeeded\ at\ [0-9]+\ \(offset\ (-?[0-9]+)\ lines?\)\.$ ]] && [ -n "$cur" ]; then
      foffsets["$cur"]+="${BASH_REMATCH[1]}:${BASH_REMATCH[2]} "
      if [ "${fstatus["$cur"]}" = clean ]; then fstatus["$cur"]=offsets; fi
    elif [[ "$line" == "error: while searching for:" ]]; then
      skipping=1
    elif [[ "$line" =~ ^error:\ (.+):\ No\ such\ file\ or\ directory$ ]]; then
      fstatus["${BASH_REMATCH[1]}"]=missing
    elif [[ "$line" =~ ^error:\ (.+):\ already\ exists\ in\ (working\ directory|index)$ ]]; then
      fstatus["${BASH_REMATCH[1]}"]=exists
    elif [[ "$line" =~ ^Applying\ patch\ (.+)\ with\ [0-9]+\ rejects?\.\.\.$ ]]; then
      cur="${BASH_REMATCH[1]}"
      fstatus["$cur"]=rejected
    elif [[ "$line" =~ ^Rejected\ hunk\ \#([0-9]+)\.$ ]] && [ -n "$cur" ]; then
      frejected["$cur"]+="${BASH_REMATCH[1]} "
      fhunks["$cur"]=$((${fhunks["$cur"]:-0} + 1))
    elif [[ "$line" =~ ^Hunk\ \#[0-9]+\ applied\ cleanly\.$ ]] && [ -n "$cur" ]; then
      fhunks["$cur"]=$((${fhunks["$cur"]:-0} + 1))
    elif [[ "$line" =~ ^(error|fatal):\ (.+)$ ]]; then
      errors+=("${BASH_REMATCH[2]}")
    fi
  done <<< "$out"

  local status=clean nbad=0 nshift=0
  for f in "${order[@]}"; do
    case "${fstatus["$f"]}" in
      rejected|missing|exists) nbad=$((nbad + 1)) ;;
      offsets) nshift=$((nshift + 1)) ;;
    esac
    if [ -z "${EDITED_SEEN["$f"]:-}" ]; then EDITED_SEEN["$f"]=1; EDITED+=("$f"); fi
  done
  if [ "$rc" -ne 0 ]; then
    status=fails
    # git refused in a way the loop above did not recognise: pass it on.
    if [ "$nbad" -eq 0 ] && [ ${#errors[@]} -eq 0 ]; then errors+=("git apply exited $rc"); fi
  elif [ "$nshift" -gt 0 ]; then
    status=offsets
  fi

  N_PATCHES=$((N_PATCHES + 1))
  case "$status" in
    clean) say "$(printf '  %-30s applies cleanly (%d files)' "$base" "${#order[@]}")" ;;
    offsets)
      N_OFFSET=$((N_OFFSET + 1))
      say "$(printf '  %-30s applies with offsets (%d of %d files shifted)' "$base" "$nshift" "${#order[@]}")" ;;
    fails)
      N_FAILED=$((N_FAILED + 1))
      if [ -z "$FIRST_FAILED" ]; then FIRST_FAILED="$base" FIRST_FAILED_AT="$N_PATCHES"; fi
      say "$(printf '  %-30s FAILS (%d of %d files)' "$base" "$nbad" "${#order[@]}")" ;;
  esac

  local -a files_json=() parts=() headers=()
  local pair hunk shift_text to i item
  for f in "${order[@]}"; do
    json_str "$f"; item="{\"path\":$JS,\"status\":\"${fstatus["$f"]}\""

    shift_text=""
    parts=()
    for pair in ${foffsets["$f"]:-}; do
      shift_text+="${shift_text:+, }#${pair%%:*} by ${pair##*:}"
      parts+=("{\"hunk\":${pair%%:*},\"lines\":${pair##*:}}")
    done
    join_json "${parts[@]}"; item+=",\"offsets\":$JS"

    case "${fstatus["$f"]}" in
      rejected)
        headers=()
        if [ -f "$WORK/$f.rej" ]; then
          mapfile -t headers < <(grep '^@@' "$WORK/$f.rej" || true)
          rm -f "$WORK/$f.rej"
        fi
        say "      $f"
        parts=()
        i=0
        for hunk in ${frejected["$f"]}; do
          say "          hunk $hunk of ${fhunks["$f"]} rejected   ${headers[$i]:-}"
          json_str "${headers[$i]:-}"; parts+=("{\"hunk\":$hunk,\"header\":$JS}")
          i=$((i + 1))
        done
        join_json "${parts[@]}"; item+=",\"hunks\":${fhunks["$f"]},\"rejected\":$JS"
        if [ -n "$shift_text" ]; then say "          other hunks shifted: $shift_text lines"; fi ;;
      missing)
        to="$(renamed_to "$f")"
        if [ -n "$to" ]; then
          say "      $f"
          say "          gone upstream: renamed to $to"
          json_str "$to"; item+=",\"renamed_to\":$JS"
        else
          say "      $f"
          say "          gone upstream: deleted, or moved beyond recognition"
        fi ;;
      exists)
        say "      $f"
        say "          the patch creates this file, and upstream now has it" ;;
      offsets)
        say "      $f   hunks shifted: $shift_text lines" ;;
    esac
    files_json+=("$item}")
  done

  parts=()
  for line in "${errors[@]}"; do
    say "      git: $line"
    json_str "$line"; parts+=("$JS")
  done
  join_json "${parts[@]}"; local errors_json="$JS"
  join_json "${files_json[@]}"
  local files_joined="$JS"
  json_str "$base"
  PATCH_JSON+=("{\"patch\":$JS,\"status\":\"$status\",\"files\":$files_joined,\"errors\":$errors_json}")
}

git -C "$WORK" checkout -q --detach "$NEW"
say ""
say "tape/$NAME/edits against ${NEW:0:10}"
for patch in "$TAPE/edits"/*.patch; do
  [ -e "$patch" ] || continue
  analyse_patch "$patch"
done
if [ "$N_PATCHES" -eq 0 ]; then say "  no patches"; fi
if [ "$N_FAILED" -gt 0 ] && [ "$FIRST_FAILED_AT" -lt "$N_PATCHES" ]; then
  say "  note: a failed patch leaves its rejected hunks out, so the patches after it were"
  say "        tried on an incomplete tree; their results can change once it is fixed."
fi

# --------------------------------------------------------------- collisions

COLLISIONS=()
if [ -d "$TAPE/files" ]; then
  while IFS= read -r -d '' path; do
    rel="${path#"$TAPE/files/"}"
    if git -C "$WORK" cat-file -e "$NEW:$rel" 2>/dev/null; then COLLISIONS+=("$rel"); fi
  done < <(find "$TAPE/files" \( -type f -o -type l \) -print0 | sort -z)
fi
say ""
if [ ${#COLLISIONS[@]} -eq 0 ]; then
  say "collisions: none (no file in tape/$NAME/files exists upstream at ${NEW:0:10})"
else
  say "collisions: ${#COLLISIONS[@]} file(s) in tape/$NAME/files that upstream now has too"
  for rel in "${COLLISIONS[@]}"; do say "  $rel"; done
fi

# ------------------------------------------------------- what moved under us

MOVED=()
MOVED_FILES_JSON=()
say ""
if [ ${#EDITED[@]} -eq 0 ] || [ "$AHEAD" -eq 0 ]; then
  say "what moved under us: nothing (no upstream commits, or no patches)"
else
  mapfile -t MOVED < <(git --literal-pathspecs -C "$WORK" log --format='%h%x09%s' "$OLD..$NEW" -- "${EDITED[@]}")
  per_file=""
  touched=0
  for f in "${EDITED[@]}"; do
    n="$(git --literal-pathspecs -C "$WORK" rev-list --count "$OLD..$NEW" -- "$f")"
    json_str "$f"; MOVED_FILES_JSON+=("{\"path\":$JS,\"commits\":$n}")
    if [ "$n" -gt 0 ]; then
      touched=$((touched + 1))
      per_file+="$(printf '  %5d  %s' "$n" "$f")"$'\n'
    fi
  done
  say "what moved under us: ${#MOVED[@]} upstream commits touched $touched of the ${#EDITED[@]} files the patches edit"
  if [ "$touched" -gt 0 ]; then
    say "  commits per file:"
    TXT+="$(sort -k1,1nr -k2 <<< "${per_file%$'\n'}" | sed 's/^/  /')"$'\n'
    say "  git log --oneline ${OLD:0:10}..${NEW:0:10} -- <those files>:"
    for line in "${MOVED[@]}"; do say "    ${line%%$'\t'*} ${line#*$'\t'}"; done
  fi
fi

# ------------------------------------------------- contribution/build rules

RULE_SPECS=(
  ':(glob)**/CONTRIBUTING*' ':(glob)**/AGENTS.md' ':(glob)**/CLAUDE.md'
  ':(glob)**/pyproject.toml' ':(glob)**/Cargo.toml' ':(glob)**/justfile'
  ':(glob)**/RELEASE-sample*' ':(glob)**/release.py'
)
# Every path the tape occupies upstream, to tell the rule files that govern
# our code from the ones in some other corner of a monorepo.
TAPE_PATHS=("${EDITED[@]}")
if [ -d "$TAPE/files" ]; then
  while IFS= read -r -d '' path; do
    TAPE_PATHS+=("${path#"$TAPE/files/"}")
  done < <(find "$TAPE/files" \( -type f -o -type l \) -print0 | sort -z)
fi
governs_tape() {
  local dir p
  # The release tooling is repository-wide wherever it is kept.
  case "${1##*/}" in release.py|RELEASE-sample*) return 0 ;; esac
  case "$1" in */*) dir="${1%/*}" ;; *) return 0 ;; esac
  # An agent's instructions file kept in .claude/ speaks for the directory above.
  dir="${dir%/.claude}"; dir="${dir%.claude}"
  [ -n "$dir" ] || return 0
  for p in "${TAPE_PATHS[@]}"; do
    case "$p" in "$dir"/*) return 0 ;; esac
  done
  return 1
}

RULES_JSON=()
say ""
if [ "$OLD" = "$NEW" ]; then
  say "contribution and build rules: unchanged (same commit)"
else
  declare -A RULE_STATUS=()
  while IFS=$'\t' read -r st path; do
    [ -n "$path" ] || continue
    RULE_STATUS["$path"]="$st"
  done < <(git -C "$WORK" diff --no-renames --name-status "$OLD" "$NEW" -- "${RULE_SPECS[@]}")
  if [ ${#RULE_STATUS[@]} -eq 0 ]; then
    say "contribution and build rules: none of these files changed in the range"
  else
    say "contribution and build rules: ${#RULE_STATUS[@]} file(s) changed in the range; re-read the starred ones"
    say "  (* governs a directory the tape touches; A added, M modified, D deleted)"
    rules_near="" rules_far=""
    while IFS=$'\t' read -r added deleted path; do
      [ -n "$path" ] || continue
      n="$(git --literal-pathspecs -C "$WORK" rev-list --count "$OLD..$NEW" -- "$path")"
      near=false mark=" "
      if governs_tape "$path"; then near=true mark="*"; fi
      word="commits"
      [ "$n" -ne 1 ] || word="commit "
      row="$(printf '  %s %s  +%-4s -%-4s %3d %s  %s' "$mark" "${RULE_STATUS["$path"]}" "$added" "$deleted" "$n" "$word" "$path")"$'\n'
      if [ "$near" = true ]; then rules_near+="$row"; else rules_far+="$row"; fi
      [ "$added" != "-" ] || added=0
      [ "$deleted" != "-" ] || deleted=0
      json_str "$path"
      RULES_JSON+=("{\"path\":$JS,\"status\":\"${RULE_STATUS["$path"]}\",\"added\":$added,\"deleted\":$deleted,\"commits\":$n,\"governs_tape\":$near}")
    done < <(git -C "$WORK" diff --no-renames --numstat "$OLD" "$NEW" -- "${RULE_SPECS[@]}")
    TXT+="$rules_near$rules_far"
  fi
fi

# Release notes: where upstream added its own over the range, against where
# ours sit. A location upstream has stopped using is how a changed rule shows.
NOTE_USED_JSON=()
NOTE_OURS_JSON=()
declare -A NOTE_USED=()
note_location() {
  if [[ "$1" =~ ^(.*/)?RELEASE/[^/]+$ ]]; then echo "${BASH_REMATCH[1]}RELEASE/"; else echo "$1"; fi
}
if [ "$AHEAD" -gt 0 ]; then
  while IFS= read -r path; do
    [ -n "$path" ] || continue
    loc="$(note_location "$path")"
    NOTE_USED["$loc"]=$((${NOTE_USED["$loc"]:-0} + 1))
  # --full-history: a note is added and deleted again within the range, and
  # the default history simplification drops both ends of that.
  done < <(git -C "$WORK" log --full-history --no-renames --diff-filter=A --name-only --format= "$OLD..$NEW" \
    -- ':(glob)**/RELEASE.*' ':(glob)**/RELEASE/*')
fi
our_notes=()
for p in "${TAPE_PATHS[@]}"; do
  if [[ "$p" =~ (^|/)RELEASE(\.[^/]*|/[^/]+)$ ]]; then our_notes+=("$p"); fi
done
if [ ${#our_notes[@]} -gt 0 ] || [ ${#NOTE_USED[@]} -gt 0 ]; then
  say ""
  say "release notes"
  if [ ${#NOTE_USED[@]} -eq 0 ]; then
    say "  upstream added none in the range, so the range says nothing about where they go"
  else
    say "  where upstream added its own in the range:"
    used_rows=""
    for loc in "${!NOTE_USED[@]}"; do
      case "$loc" in */) shown="$loc<slug>" ;; *) shown="$loc" ;; esac
      used_rows+="$(printf '    %4d  %s' "${NOTE_USED["$loc"]}" "$shown")"$'\n'
      json_str "$loc"; NOTE_USED_JSON+=("{\"location\":$JS,\"added\":${NOTE_USED["$loc"]}}")
    done
    TXT+="$(sort -k1,1nr -k2 <<< "${used_rows%$'\n'}")"$'\n'
  fi
  for p in "${our_notes[@]}"; do
    loc="$(note_location "$p")"
    n="${NOTE_USED["$loc"]:-0}"
    if [ "$n" -gt 0 ]; then
      say "  ours: $p   location still in use upstream"
    elif [ ${#NOTE_USED[@]} -gt 0 ]; then
      say "  ours: $p   LOCATION NOT USED upstream in this range: check the release rules"
    else
      say "  ours: $p"
    fi
    json_str "$p"; NOTE_OURS_JSON+=("{\"path\":$JS,\"upstream_added_here\":$n}")
  done
fi

# ------------------------------------------------------------------ verdict

STATUS=0
if [ "$N_FAILED" -gt 0 ] || [ ${#COLLISIONS[@]} -gt 0 ]; then STATUS=1; fi
say ""
if [ "$N_FAILED" -gt 0 ]; then
  RESULT="the tape does NOT apply to ${NEW:0:10}: $N_FAILED of $N_PATCHES patches fail"
elif [ "$N_OFFSET" -gt 0 ]; then
  RESULT="the tape applies to ${NEW:0:10}, $N_OFFSET of $N_PATCHES patches with offsets"
else
  RESULT="the tape applies cleanly to ${NEW:0:10}"
fi
if [ ${#COLLISIONS[@]} -gt 0 ]; then RESULT+="; ${#COLLISIONS[@]} file(s) collide"; fi
say "result: $RESULT"
if [ "$STATUS" -eq 0 ] && [ "$OLD" != "$NEW" ]; then
  say "        (that a patch applies does not mean it works: build and run the suites)"
fi

[ "$JSON" -eq 1 ] || printf '%s' "$TXT"

# ----------------------------------------------------------------- the move

MOVED_PIN=false
DERIVE="not run"

# Give `git apply --3way` its merge bases. A patch records the blob it was
# cut against, and for a file that an earlier patch also edits that blob is
# in no upstream commit: it exists only where the tape was last applied.
# Re-applying the tape to the old pin in a throwaway index writes them.
prime_threeway() {
  local dest="$ROOT/build/$1" tape index patch
  tape="$(tree_tape "$1")"
  if [ -z "$tape" ] || [ ! -d "$dest/.git" ]; then return 0; fi
  index="$(mktemp)"
  if GIT_INDEX_FILE="$index" git -C "$dest" read-tree "$OLD" 2>/dev/null; then
    for patch in "$ROOT/tape/$tape/edits"/*.patch; do
      [ -e "$patch" ] || continue
      GIT_INDEX_FILE="$index" git -C "$dest" apply --cached --whitespace=nowarn "$patch" 2>/dev/null || break
    done
  fi
  rm -f "$index"
}

how_to_resolve() {
  local tree
  echo
  if [ "$N_FAILED" -gt 0 ]; then
    echo "The tape does not apply to upstream/$NAME at ${NEW:0:10}. upstream/$NAME is checked out"
    echo "there now; nothing is staged or committed."
  else
    echo "scripts/derive.sh failed, and not on a patch: see its error above. upstream/$NAME is"
    echo "checked out at ${NEW:0:10} now; nothing is staged or committed."
  fi
  for tree in "${TREES[@]}"; do
    [ -n "$(tree_tape "$tree")" ] && [ "$N_FAILED" -gt 0 ] || continue
    cat <<EOF

To resolve, in build/$tree (at the new pin, with the tape applied up to
the patch that failed${FIRST_FAILED:+, $FIRST_FAILED}):

    cd build/$tree
    git add -u && base=\$(git write-tree)    # the pin + the patches that did apply
    git apply --3way --whitespace=nowarn ../../tape/$NAME/edits/<patch>
    # fix the conflicts it leaves; if <patch> is not the last one, rewrite it now:
    #     git reset -q && git diff --full-index \$base > ../../tape/$NAME/edits/<patch>
    # and repeat from 'git add -u' for each patch after it.
    git reset -q                            # capture.sh reads the working tree, not the index
    cd ../.. && scripts/capture.sh $tree     # rewrites the last patch and files/

Then scripts/check-tape.sh, build, and run the suites: a patch that applies
is not a patch that works.
EOF
  done
  echo
  echo "To go back to ${OLD:0:10}:"
  echo
  echo "    git submodule update upstream/$NAME"
  echo "    scripts/derive.sh --force ${TREES[*]}"
}

move_pin() {
  if [ "$OLD" = "$NEW" ]; then
    echo
    echo "upstream/$NAME is already at ${NEW:0:10}; nothing to move."
    return 0
  fi
  echo
  echo "moving upstream/$NAME: ${OLD:0:10} -> ${NEW:0:10}"
  # From the scratch clone, so that the commit checked out is the commit
  # that was just reported on, whatever the remote has done since.
  git -C "$WORK" update-ref refs/heads/bump-new "$NEW"
  git -C "$SUB" fetch -q --no-tags "$WORK" refs/heads/bump-new
  git -C "$SUB" checkout -q --detach "$NEW"
  MOVED_PIN=true

  local tree
  for tree in "${TREES[@]}"; do
    # derive.sh fetches the submodule's branches into an existing build
    # tree, and the new pin is on none of them (the submodule's HEAD is
    # detached), so hand it over first.
    if [ -d "$ROOT/build/$tree/.git" ]; then
      git -C "$ROOT/build/$tree" fetch -q --no-tags "$SUB" HEAD
    fi
  done

  echo "running scripts/derive.sh ${TREES[*]}"
  if "$ROOT/scripts/derive.sh" "${TREES[@]}"; then
    DERIVE="ok"
    echo
    echo "upstream/$NAME is at ${NEW:0:10} and its build trees are re-derived. Nothing is staged"
    echo "or committed. Build and run the suites; then \`git add upstream/$NAME\` records the"
    echo "new pin; \`git submodule update upstream/$NAME\` and scripts/derive.sh go back to ${OLD:0:10}."
    if [ ${#COLLISIONS[@]} -gt 0 ]; then
      echo
      echo "But ${#COLLISIONS[@]} file(s) of tape/$NAME/files now overwrite a file upstream has (listed"
      echo "above). Rename or drop ours in the build tree, then scripts/capture.sh."
    fi
  else
    DERIVE="failed"
    STATUS=1
    for tree in "${TREES[@]}"; do prime_threeway "$tree"; done
    how_to_resolve
  fi
}

if [ "$DRY" -eq 0 ]; then
  # With --json, stdout is the JSON object alone.
  if [ "$JSON" -eq 1 ]; then move_pin >&2; else move_pin; fi
fi

# --------------------------------------------------------------------- json

if [ "$JSON" -eq 1 ]; then
  dry=false
  [ "$DRY" -eq 0 ] || dry=true
  json_str "$URL"; j_url="$JS"
  json_str "$REF_LABEL"; j_ref="$JS"
  json_str "$OLD_VERSION"; j_oldv="$JS"
  json_str "$NEW_VERSION"; j_newv="$JS"
  json_str "$RESULT"; j_result="$JS"
  parts=()
  for rel in "${COLLISIONS[@]}"; do json_str "$rel"; parts+=("$JS"); done
  join_json "${parts[@]}"; j_collisions="$JS"
  parts=()
  for line in "${MOVED[@]}"; do
    json_str "${line#*$'\t'}"; parts+=("{\"commit\":\"${line%%$'\t'*}\",\"subject\":$JS}")
  done
  join_json "${parts[@]}"; j_moved="$JS"
  join_json "${MOVED_FILES_JSON[@]}"; j_moved_files="$JS"
  join_json "${PATCH_JSON[@]}"; j_patches="$JS"
  join_json "${RULES_JSON[@]}"; j_rules="$JS"
  join_json "${NOTE_USED_JSON[@]}"; j_note_used="$JS"
  join_json "${NOTE_OURS_JSON[@]}"; j_note_ours="$JS"
  cat <<EOF
{
  "upstream": "$NAME",
  "url": $j_url,
  "dry_run": $dry,
  "ref": $j_ref,
  "old": {"commit": "$OLD", "version": $j_oldv},
  "new": {"commit": "$NEW", "version": $j_newv},
  "commits": $AHEAD,
  "commits_only_in_old": $BEHIND,
  "shallow": $SHALLOW,
  "patches": $j_patches,
  "collisions": $j_collisions,
  "moved_under_us": {"files": $j_moved_files, "commits": $j_moved},
  "rule_files": $j_rules,
  "release_notes": {"upstream_added": $j_note_used, "ours": $j_note_ours},
  "pin_moved": $MOVED_PIN,
  "derive": "$DERIVE",
  "result": $j_result,
  "exit": $STATUS
}
EOF
fi

exit "$STATUS"
