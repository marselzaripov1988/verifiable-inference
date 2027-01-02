#!/usr/bin/env bash
# Build agent-root.squashfs and agent-root.verity from the current commit.
# Needs Docker and an image with squashfs-tools and cryptsetup-bin (TEE.md).
set -euo pipefail

if [[ $# != 3 ]]; then
    echo "Usage: $0 SNPGUEST_BINARY TOOLS_IMAGE OUTPUT_DIR" >&2
    exit 2
fi
snpguest=$1
tools=$2
output=$3
root=$(cd "$(dirname "$0")/../.." && pwd)
commit=$(git -C "$root" rev-parse HEAD)
[[ ! -e $output ]]
mkdir -p "$output"

stage=$(mktemp -d)
container=
trap 'rm -rf -- "$stage"; [[ -z $container ]] || docker rm "$container" >/dev/null' EXIT
mkdir "$stage/source" "$stage/tee"
# Only committed files enter the measured image.
git -C "$root" -c core.autocrlf=false archive "$commit" protocol | tar -x -C "$stage/source"
cp "$snpguest" "$stage/tee/snpguest"
docker build -q -f "$stage/source/protocol/agent/Dockerfile" -t "vi-agent-base:$commit" "$stage/source"
docker build -f "$stage/source/protocol/agent/Dockerfile.tee" \
    --build-arg "BASE=vi-agent-base:$commit" -t "vi-agent-runtime:$commit" "$stage/tee"
container=$(docker create "vi-agent-runtime:$commit")
# Fixed times, salt and UUID make the root hash repeatable for the same image.
docker export "$container" | docker run --rm -i "$tools" sh -ec '
    mksquashfs - /tmp/agent-root.squashfs -tar -quiet -no-progress \
        -all-time 0 -mkfs-time 0 -comp gzip >&2
    salt=$(printf "vi-agent-root" | sha256sum | cut -d" " -f1)
    veritysetup format --salt "$salt" --uuid 00000000-0000-4000-8000-000000000001 \
        /tmp/agent-root.squashfs /tmp/agent-root.verity >/tmp/format
    sed -n "s/^Root hash:[[:space:]]*//p" /tmp/format >/tmp/root-hash
    veritysetup verify /tmp/agent-root.squashfs /tmp/agent-root.verity "$(cat /tmp/root-hash)"
    tar -C /tmp -c agent-root.squashfs agent-root.verity root-hash
' | tar -x -C "$output"
printf '%s\n' "$commit" >"$output/commit"
echo "dm-verity root: $(cat "$output/root-hash")"
