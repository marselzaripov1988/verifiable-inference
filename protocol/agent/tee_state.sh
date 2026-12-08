#!/bin/sh
# Loaded by the measured init after the verified root and SEV device are ready.

find_prepared_root() (
    found=
    for candidate in $(blkid -c /dev/null -t TYPE=ext4 -o device); do
        mount -t ext4 -o ro,noload,nosuid,nodev,noexec "$candidate" /state-disk || continue
        if [ -f /state-disk/etc/fstab ] && [ -d /state-disk/var ] &&
            { [ "$(cat /state-disk/initialize-agent 2>/dev/null || true)" = "$account $epoch" ] ||
              [ -f /state-disk/agent.luks ]; }; then
            if [ -n "$found" ]; then
                umount /state-disk
                return 1
            fi
            found=$candidate
        fi
        umount /state-disk || return 1
    done
    [ -n "$found" ] || return 1
    printf '%s\n' "$found"
)

open_runtime_state() {
    while IFS= read -r module; do
        insmod "$module" || return 1
    done </modules/state
    uuid=$(cat /probe/state-partuuid)
    for delay in 1 1 1 1 1; do
        if [ "$uuid" = prepared-root ]; then
            state_device=$(find_prepared_root || true)
        else
            state_device=$(blkid -c /dev/null -t "PARTUUID=$uuid" -o device 2>/dev/null || true)
        fi
        [ -b "$state_device" ] && break
        sleep "$delay"
    done
    [ -b "$state_device" ] || return 1
    mount -t ext4 -o nosuid,nodev,noexec "$state_device" /state-disk || return 1
    storage=/state-disk
    if [ -f /probe/state-directory ]; then
        storage=/state-disk/$(cat /probe/state-directory)
        if [ ! -e "$storage" ] && [ ! -L "$storage" ]; then
            mkdir -m 0700 "$storage" || return 1
            ( umask 077; set -C; printf '%s %s\n' "$account" "$epoch" >"$storage/initialize-agent" ) || return 1
            sync
        fi
        [ -d "$storage" ] && [ ! -L "$storage" ] || return 1
    fi
    image=$storage/agent.luks
    marker=$storage/initialize-agent
    mapper=/dev/mapper/vi-agent-state
    state_mount=/guest/run/state
    key=/guest/run/.state-key
    mkdir -m 0700 "$state_mount" || return 1
    umask 077
    # 0x09 binds the key to both guest policy and the measured launch image.
    PATH=/usr/local/bin:/usr/bin:/bin:/sbin chroot /guest \
        snpguest key /run/.state-key vcek --guest_field_select 9 --vmpl 0 || return 1
    if [ ! -e "$image" ] && [ ! -L "$image" ] &&
        [ "$(cat "$marker" 2>/dev/null || true)" = "$account $epoch" ]; then
        # Leave the final filename untouched if provisioning is interrupted.
        staging=$storage/agent.luks.new
        [ ! -e "$staging" ] && [ ! -L "$staging" ] || return 1
        truncate -s 256M "$staging" || return 1
        cryptsetup luksFormat --batch-mode --type luks2 --pbkdf pbkdf2 \
            --integrity hmac-sha256 --key-file "$key" "$staging" || return 1
        cryptsetup open --key-file "$key" "$staging" vi-agent-state || return 1
        mkfs.ext4 -q "$mapper" || return 1
        cryptsetup close vi-agent-state || return 1
        sync
        mv "$staging" "$image" || return 1
        initialized=1
    fi

    [ -f "$image" ] && [ ! -L "$image" ] || return 1
    cryptsetup open --key-file "$key" "$image" vi-agent-state || return 1
    rm -f "$key"
    e2fsck -p "$mapper" || [ "$?" = 1 ] || return 1
    mount -t ext4 -o nosuid,nodev,noexec "$mapper" "$state_mount" || return 1
    if [ "${initialized:-0}" = 1 ]; then
        rm -f "$marker" || return 1
        sync
    fi
    stage "VI_RUNTIME_STATE=mounted"
}
