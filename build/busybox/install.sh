#!/bin/sh
# After a successful signed Alpine update, recheck the actual runtime packages.
set -eu
out=/tmp/busybox-package
test "$#" -eq 3
meets_floor() {
    for requirement do
        apk info -e "$requirement" >/dev/null || return 1
    done
}
if meets_floor "$@"; then
    echo "Using Alpine BusyBox packages"
    exit 0
fi
previous=$(cat "$out/source/previous")
version=$(cat "$out/source/version")
test "$(apk version -t "$version" "$previous")" = ">"
for package in busybox busybox-binsh ssl_client; do
    apk info -e "$package=$previous" >/dev/null
done
# Validate every signed payload before APK starts the transaction.
offline_apk() {
    apk "$1" --no-network --repositories-file /dev/null --keys-dir "$out/keys" \
        "$out/busybox-$version.apk" "$out/busybox-binsh-$version.apk" "$out/ssl_client-$version.apk"
}
offline_apk verify
offline_apk add
meets_floor "$@"
for package in busybox busybox-binsh ssl_client; do
    apk info -e "$package=$version" >/dev/null
done
mkdir -p /usr/share/busybox-source
cp -R "$out/source/." /usr/share/busybox-source/
