#!/usr/bin/env bash
# Shared by the scripts in this directory. Source it; do not run it.

# Which submodule under upstream/ a build tree is cut from.
tree_upstream() {
  case "$1" in
    hypothesis-pristine|hypothesis-hegel) echo hypothesis ;;
    hegel) echo hegel ;;
    *) echo "error: unknown build tree '$1' (hypothesis-pristine, hypothesis-hegel, hegel)" >&2; return 1 ;;
  esac
}

# Which directory under tape/ is laid over a build tree (empty: none).
tree_tape() {
  case "$1" in
    hypothesis-pristine) echo "" ;;
    hypothesis-hegel) echo hypothesis ;;
    hegel) echo hegel ;;
    *) return 1 ;;
  esac
}

# Both upstreams keep some files in Git LFS (website images, libraries built
# for other frontends). Where git-lfs is installed, checking them out of a
# clone of a submodule tries to download them from that clone's origin, the
# submodule, which does not have them, and the checkout fails. Nothing here
# uses those files: in this clone they stay the pointer files that git holds.
# Call it after the clone and before anything that writes the working tree.
no_lfs() {
  git -C "$1" config filter.lfs.smudge ""
  git -C "$1" config filter.lfs.process ""
  git -C "$1" config filter.lfs.required false
}

# A fingerprint of everything in a build tree that differs from its pinned
# commit: edits to tracked files, and untracked files that are not ignored.
tree_hash() {
  local dir="$1"
  {
    git -C "$dir" diff HEAD
    git -C "$dir" ls-files --others --exclude-standard -z | sort -z \
      | (cd "$dir" && xargs -0 -r sha256sum)
  } | sha256sum | cut -d' ' -f1
}
