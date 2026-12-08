#!/bin/sh
set -eu
export PATH=/bin:/sbin

finish() {
    if [ -n "${evidence_dir:-}" ]; then
        sync
        umount /evidence || echo "VI_EVIDENCE_UNMOUNT=failed"
    fi
    sync
    poweroff -f
    while :; do sleep 60; done
}

fail() {
    stage "VI_BOOT_PROBE_FAILURE=$1"
    finish
}

stage() {
    printf '%s\n' "$1"
    if [ -n "${evidence_dir:-}" ]; then
        printf '%s\n' "$1" >>"$evidence_dir/stages.log"
        sync
    fi
}

open_evidence_disk() {
    uuid=$(cat /probe/evidence-partuuid)
    directory="/evidence/vi-agent-probe/$1"
    insmod /modules/nls_iso8859-1.ko || return 1
    for delay in 1 1 1 1 1; do
        device=$(blkid -c /dev/null -t "PARTUUID=$uuid" -o device 2>/dev/null || true)
        [ -b "$device" ] && break
        sleep "$delay"
    done
    [ -b "$device" ] || return 1
    mount -t vfat -o ro,nosuid,nodev,noexec "$device" /evidence || return 1
    if [ "$(cat "$directory/ready" 2>/dev/null || true)" != "$1" ] ||
        [ -e "$directory/stages.log" ]; then
        umount /evidence || true
        return 1
    fi
    mount -o remount,rw,nosuid,nodev,noexec "$device" /evidence || return 1
    evidence_dir=$directory
}

configure_network() {
    read -r address gateway mac dns </probe/network
    interface=
    for path in /sys/class/net/*; do
        if [ "$(cat "$path/address")" = "$mac" ]; then
            interface=${path##*/}
            break
        fi
    done
    [ -n "$interface" ] || return 1
    ip link set "$interface" up || return 1
    ip addr add "$address" dev "$interface" || return 1
    ip route add "$gateway/32" dev "$interface" || return 1
    ip route add default via "$gateway" dev "$interface" || return 1
}

serve_evidence() {
    configure_network || return 1
    mkdir -m 0755 "/run/public/$1" || return 1
    cp /guest/run/evidence/report.bin /guest/run/evidence/public_key.hex "/run/public/$1/" || return 1
    httpd -p "${address%/*}:22" -h /run/public || return 1
}

mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
mount -t tmpfs -o mode=0755,nosuid,nodev tmpfs /run
mount -t tmpfs -o mode=1777,nosuid,nodev tmpfs /tmp
exec >/dev/console 2>&1

read -r account epoch nonce </probe/challenge
if [ -f /probe/evidence-partuuid ]; then
    open_evidence_disk "$nonce" || fail evidence_disk
fi
stage "VI_INIT=started"

while IFS= read -r module; do
    insmod "$module" || fail "module:$module"
done </modules/required
# SEV-SNP is absent during the local QEMU run. Record failures before testing the proxy.
while IFS= read -r module; do
    if detail=$(insmod "$module" 2>&1); then
        stage "VI_SEV_MODULE=${module##*/}:loaded"
    else
        stage "VI_SEV_MODULE=${module##*/}:failed:$detail"
    fi
done </modules/sev

root_hash=$(cat /probe/root-hash)
veritysetup verify /probe/agent-root.squashfs /probe/agent-root.verity "$root_hash" ||
    fail verity
veritysetup open /probe/agent-root.squashfs vi-agent /probe/agent-root.verity "$root_hash" ||
    fail mapping
mount -t squashfs -o ro,nosuid,nodev /dev/mapper/vi-agent /guest || fail mount
stage "VI_VERITY_ROOT=$root_hash"

mount -t tmpfs -o mode=0755,nosuid tmpfs /guest/dev
for device in null urandom; do
    touch "/guest/dev/$device"
    mount --bind "/dev/$device" "/guest/dev/$device"
done
mount -t tmpfs -o mode=1777,nosuid,nodev tmpfs /guest/tmp
mount -t tmpfs -o mode=0700,nosuid,nodev tmpfs /guest/run
ip link set lo up

if ! chroot /guest /usr/local/bin/python3 /app/protocol/agent/test_proxy.py >/run/proxy-test.log 2>&1; then
    tail -30 /run/proxy-test.log
    fail proxy
fi
stage "VI_PROXY_TESTS=passed"

if [ -c /dev/sev-guest ]; then
    touch /guest/dev/sev-guest
    mount --bind /dev/sev-guest /guest/dev/sev-guest
    if [ -f /probe/runtime.env ]; then
        configure_network || fail runtime_network
        [ -n "$dns" ] || fail runtime_dns
        printf 'nameserver %s\n' "$dns" >/run/resolv.conf
        mount --bind /run/resolv.conf /guest/etc/resolv.conf || fail runtime_dns
        cp /probe/runtime.env /probe/owner-ca.pem /guest/run/ || fail runtime_config
        set --
        if [ -f /probe/state-partuuid ]; then
            . /probe/tee_state.sh
            open_runtime_state || fail runtime_state
            set -- --state-dir /run/state
        fi
        stage "VI_RUNTIME=starting"
        PATH=/usr/local/bin:/usr/bin:/bin:/sbin chroot /guest \
            /usr/local/bin/python3 /app/protocol/agent/tee_runtime.py \
            --account "$account" --epoch "$epoch" --nonce "$nonce" \
            --settings /run/runtime.env --owner-ca /run/owner-ca.pem "$@" || fail runtime
        finish
    fi
    if ! PATH=/usr/local/bin:/usr/bin:/bin:/sbin chroot /guest \
        /usr/local/bin/python3 /app/protocol/agent/tee_snp.py attest \
        --account "$account" --epoch "$epoch" --nonce "$nonce" \
        --key-file /run/runtime.key --output /run/evidence >/run/attest.log 2>&1; then
        tail -20 /run/attest.log >&2
        if [ -n "${evidence_dir:-}" ]; then
            tail -20 /run/attest.log >"$evidence_dir/attest-error.log" || true
        fi
        fail attestation
    fi
    if [ -n "${evidence_dir:-}" ]; then
        for file in report.bin public_key.hex; do
            cp "/guest/run/evidence/$file" "$evidence_dir/$file.tmp" &&
                mv "$evidence_dir/$file.tmp" "$evidence_dir/$file" || fail evidence_write
        done
        stage "VI_EVIDENCE_DISK=written"
    fi
    printf 'VI_PUBLIC_KEY=%s\n' "$(cat /guest/run/evidence/public_key.hex)"
    printf 'VI_SNP_REPORT=%s\n' "$(base64 /guest/run/evidence/report.bin | tr -d '\n')"
    if [ -f /probe/network ]; then
        mkdir -m 0755 /run/public
        serve_evidence "$nonce" || fail evidence_network
        stage "VI_BOOT_PROBE=passed"
        printf '\n%s\n' "VI_BOOT_PROBE=passed (evidence available for 5 minutes)" >/dev/tty0 || true
        sleep 300
        finish
    fi
else
    stage "VI_SEV_GUEST=unavailable"
    [ ! -f /probe/runtime.env ] || fail runtime_attestation
fi
stage "VI_BOOT_PROBE=passed"
finish
