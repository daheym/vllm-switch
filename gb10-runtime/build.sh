#!/usr/bin/env bash
# Build a review candidate in a fresh context. Never replace the live tag or local pin.
set -euo pipefail
umask 077
here=$(cd -- "$(dirname -- "$0")" && pwd)
source_rev=16916ca8d880553d3fa46e40715654c1b6d2f2c3
recipe_rev=340d87d68cd44bc9f7c4ee44d89de993028b1b9a
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cd "$work"
cp "$here"/{Dockerfile,.dockerignore} .
fetch_tree() {
    local path=$1 remote=$2 revision=$3
    git init --quiet "$path"
    git -C "$path" fetch --no-tags --depth=1 "$remote" "$revision"
    git -C "$path" checkout --quiet --detach FETCH_HEAD
    test "$(git -C "$path" rev-parse HEAD)" = "$revision"
}
# A local source root supports checking a previous build without contacting the network.
if [[ -n ${SWITCH_SOURCE_ROOT:-} ]]; then
    root=$(realpath -- "$SWITCH_SOURCE_ROOT")
    fetch_tree mistral "$root/mistral" "$source_rev"
    fetch_tree gb10 "$root/gb10" "$recipe_rev"
else
    fetch_tree mistral https://github.com/mistral/Mistral5-NemoChonk-Preview.git "$source_rev"
    fetch_tree gb10 https://github.com/tonyd2wild/Mistral5-NemoChonk-Nano-DGX-Spark.git "$recipe_rev"
fi
sha256sum --check <<'HASHES'
4bca1f46d25c94cf0184e0c9f4a4a0bf7b9225fc42ab62b6fdb65b422324dec4  gb10/patches/all_patches.diff
c86d07010a9cac9cec4b8d3c995e0b1d7c85df40f67fce91f6d27f3c350776e1  gb10/scripts/constraints.txt
HASHES
git -C mistral apply --check ../gb10/patches/all_patches.diff
git -C mistral apply ../gb10/patches/all_patches.diff
if [[ "$#" = 1 && "$1" == "--check" ]]; then
    echo "Sources and patch checked. No image built."
    exit 0
fi
if [[ "$#" -ne 0 ]]; then
    echo "Usage: bash build.sh [--check]" >&2
    exit 1
fi
tag="switch-local/mistral5-gb10:candidate-$(date -u +%Y%m%dT%H%M%SZ)"
docker build --pull=false --progress=plain --tag "$tag" .
docker image inspect --format 'Candidate {{.Id}} {{.Architecture}}' "$tag"
printf 'Review %s before pinning it in Switch.\n' "$tag"
