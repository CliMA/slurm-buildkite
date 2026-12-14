#!/bin/bash
# Copies large artifacts from CI build depots into the shared prefetch depot.
set -euo pipefail

SHARED=${SHARED:-/resnick/groups/esm/PrefetchedArtifacts/artifacts}
BUILDS=${BUILDS:-/resnick/scratch/esm/slurm-buildkite}
MIN_MB=${MIN_MB:-50}

# Partial copies of read-only artifacts need u+w before rm
cleanup() {
    [[ -n ${1:-} && -e $1 ]] || return 0
    chmod -R u+w "$1" 2>/dev/null || true
    rm -rf "$1"
}
trap 'cleanup "${tmp:-}"' EXIT

# Pipeline-wide depots, then per-build depots
for src in "$BUILDS"/*/depot/*/artifacts/* "$BUILDS"/*/*/depot/*/artifacts/*; do
    hash=$(basename "$src")
    # Pkg downloads into jl_* temp dirs and renames them when done, so hash names are complete
    [[ $hash =~ ^[0-9a-f]{40}$ ]] || continue
    [[ -e $SHARED/$hash ]] && continue
    mb=$(du -sm "$src" 2>/dev/null | cut -f1) || continue
    (( mb >= MIN_MB )) || continue
    tmp=$(mktemp -d "$SHARED/.tmp_XXXXXX")
    if cp -a "$src/." "$tmp/" && chmod -R g+rX "$tmp" && mv -T "$tmp" "$SHARED/$hash"; then
        echo "$hash  $mb MB"
    else
        cleanup "$tmp"
    fi
done
