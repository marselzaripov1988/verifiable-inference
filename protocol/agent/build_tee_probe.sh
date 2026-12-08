#!/usr/bin/env bash
# Build inside a disposable Ubuntu 24.04 container with the tools listed in TEE.md.
set -euo pipefail

if [[ $# != 6 ]]; then
    echo "Usage: $0 KERNEL_TREE PAYLOAD_DIR ROOT_HASH TEST_ACCOUNT EPOCH NONCE" >&2
    exit 2
fi
kernel_tree=$(realpath "$1")
payload_dir=$(realpath "$2")
root_hash=$3
account=$4
epoch=$5
nonce=$6
[[ $root_hash =~ ^[0-9a-f]{64}$ && $account =~ ^axm1[0-9a-z]{58}$ ]]
[[ $epoch =~ ^[0-9]+$ && $nonce =~ ^[0-9a-f]{64}$ ]]

abi=6.8.0-151-generic
kernel="$kernel_tree/boot/vmlinuz-$abi"
source_dir=$(dirname "$(realpath "$0")")
[[ -s $kernel ]]
[[ ! -e $payload_dir/vi-agent-probe.efi ]]
if [[ ${VI_PROBE_TAMPER:-0} != 1 ]]; then
    veritysetup verify "$payload_dir/agent-root.squashfs" "$payload_dir/agent-root.verity" "$root_hash"
fi

stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
root=$stage/root
mkdir -p "$root"/{bin,sbin,dev,proc,sys,run,tmp,guest,probe,modules,evidence,state-disk}
install -m 755 "$source_dir/tee_probe_init.sh" "$root/init"
install -m 755 "$(command -v busybox)" "$root/bin/busybox"
for applet in sh mount umount cat insmod touch ip chroot tail base64 tr sync poweroff sleep httpd mkdir cp mv rm; do
    ln -s busybox "$root/bin/$applet"
done

tools=(veritysetup blkid)
if [[ -f $payload_dir/state-partuuid ]]; then
    tools+=(cryptsetup mkfs.ext4 e2fsck truncate)
fi
for tool in "${tools[@]}"; do
    path=$(command -v "$tool")
    install -m 755 "$path" "$root/sbin/$tool"
    while IFS= read -r library; do
        cp -L --parents "$library" "$root"
    done < <(ldd "$path" | awk '/=> \// {print $3} /^[[:space:]]*\// {print $1}')
done

depmod -b "$kernel_tree" "$abi"
if [[ -f $payload_dir/evidence-partuuid ]]; then
    partition=$(cat "$payload_dir/evidence-partuuid")
    partition=${partition%$'\r'}
    [[ $partition =~ ^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$ ]]
    printf '%s\n' "$partition" >"$root/probe/evidence-partuuid"
    charset=$(modinfo -b "$kernel_tree" -k "$abi" -n nls_iso8859-1)
    zstd -qd "$charset" -o "$root/modules/nls_iso8859-1.ko"
fi

stage_modules() {
    local list=$1 modules module name
    shift
    modules=$(
        for driver in "$@"; do
            modprobe -d "$kernel_tree" -S "$abi" --show-depends "$driver" || exit 1
        done | awk '$1 == "insmod" && !seen[$2]++ {print $2}'
    )
    : >"$root/modules/$list"
    while IFS= read -r module; do
        [[ -n $module ]] || continue
        name=$(basename "${module%.zst}")
        if [[ ! -e $root/modules/$name ]]; then
            if [[ $module == *.zst ]]; then
                zstd -qd "$module" -o "$root/modules/$name"
            else
                cp "$module" "$root/modules/$name"
            fi
        fi
        printf '/modules/%s\n' "$name" >>"$root/modules/$list"
    done <<<"$modules"
}
stage_modules required loop dm_verity squashfs
stage_modules sev sev-guest

if [[ -f $payload_dir/state-partuuid ]]; then
    [[ -s $payload_dir/runtime.env ]]
    partition=$(cat "$payload_dir/state-partuuid")
    partition=${partition%$'\r'}
    [[ $partition == prepared-root || $partition =~ ^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$ ]]
    printf '%s\n' "$partition" >"$root/probe/state-partuuid"
    if [[ -f $payload_dir/state-directory ]]; then
        directory=$(cat "$payload_dir/state-directory")
        directory=${directory%$'\r'}
        [[ $partition != prepared-root && $directory =~ ^vi-agent-[a-z0-9-]{1,32}$ ]]
        printf '%s\n' "$directory" >"$root/probe/state-directory"
    fi
    install -m 755 "$source_dir/tee_state.sh" "$root/probe/tee_state.sh"
    stage_modules state dm_crypt dm_integrity authenc virtio_blk virtio_scsi sd_mod
    awk 'NR == FNR { loaded[$0] = 1; next } !($0 in loaded)' \
        "$root/modules/required" "$root/modules/state" >"$root/modules/state.new"
    mv "$root/modules/state.new" "$root/modules/state"
fi

cp "$payload_dir/"agent-root.{squashfs,verity} "$root/probe/"
if [[ ${VI_PROBE_TAMPER:-0} == 1 ]]; then
    python3 - "$root/probe/agent-root.squashfs" <<'PY'
import sys

with open(sys.argv[1], "r+b") as image:
    image.seek(4096)
    original = image.read(1)
    image.seek(4096)
    image.write(bytes([original[0] ^ 1]))
PY
fi
printf '%s\n' "$root_hash" >"$root/probe/root-hash"
printf '%s %s %s\n' "$account" "$epoch" "$nonce" >"$root/probe/challenge"
if [[ -f $payload_dir/network.conf ]]; then
    install -m 644 "$payload_dir/network.conf" "$root/probe/network"
fi
if [[ -f $payload_dir/runtime.env ]]; then
    [[ -s $payload_dir/network.conf && -s $payload_dir/owner-ca.pem && ! -f $payload_dir/evidence-partuuid ]]
    install -m 644 "$payload_dir/runtime.env" "$root/probe/runtime.env"
    openssl x509 -in "$payload_dir/owner-ca.pem" -out "$root/probe/owner-ca.pem"
fi
(
    cd "$root"
    # The pinned package contents and a fixed mtime keep the embedded archive repeatable.
    find . -exec touch -h -d @0 {} +
    find . -print0 | LC_ALL=C sort -z | cpio --quiet --null -o -H newc --reproducible | gzip -n -1
) >"$stage/initrd"
ukify build --linux "$kernel" --initrd "$stage/initrd" \
    --stub /usr/lib/systemd/boot/efi/linuxx64.efi.stub \
    --cmdline 'console=tty0 console=ttyS0,115200 rdinit=/init panic=3' \
    --output "$payload_dir/vi-agent-probe.efi"
sha256sum "$payload_dir/vi-agent-probe.efi"
