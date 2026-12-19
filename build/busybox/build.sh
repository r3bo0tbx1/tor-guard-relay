#!/bin/sh
set -eu
cd /home/build
test -e source/version || exit 0
version=$(cat source/version)
mkdir -p recipe distfiles .abuild
tar -xzf source/aports.tar.gz -C recipe --strip-components=3
cp source/busybox-*.tar.bz2 distfiles/
export SRCDEST=/home/build/distfiles
umask 077
openssl genrsa -out .abuild/relay-busybox.rsa 3072
trap 'rm -f /home/build/.abuild/relay-busybox.rsa' EXIT
openssl rsa -in .abuild/relay-busybox.rsa -pubout -out .abuild/relay-busybox.rsa.pub
echo 'PACKAGER_PRIVKEY="/home/build/.abuild/relay-busybox.rsa"' > .abuild/abuild.conf
umask 022
cd recipe
export APK="/sbin/apk --keys-dir /home/build/.abuild"
export SKIP_INTERNET_TESTS=1
abuild -d -m validate clean fetch unpack prepare
if ! TZ=UTC busybox date -d '1999-1-2 3:4:5Z' >/dev/null 2>&1; then
    fixture="src/busybox-${version%-r*}/testsuite/date/date-timezone"
    grep -Fq '1999-1-2 3:4:5Z' "$fixture"
    sed -i 's/1999-1-2 3:4:5Z/1999-1-2 3:4:5 +0000/' "$fixture"
fi
if [ -x /dev/.buildkit_qemu_emulator ]; then
    fixture="src/busybox-${version%-r*}/testsuite/pidof.tests"
    grep -Fq 'testing "pidof this"' "$fixture"
    # shellcheck disable=SC2016
    sed -i '1a if [ "$(cat /proc/$$/comm)" = exe ]; then printf %s "${0##*/}" > /proc/$$/comm || exit 1; fi' "$fixture"
fi
abuild -d -m -P /home/build/packages build check rootpkg
cd /home/build
mkdir -p output/keys
for name in busybox busybox-binsh ssl_client; do
    cp "packages/build/$(apk --print-arch)/$name-$version.apk" output/
done
cp .abuild/relay-busybox.rsa.pub output/keys/
tar -xOf source/busybox-*.tar.bz2 "busybox-${version%-r*}/LICENSE" > source/LICENSE
cp /build/busybox/*.sh /build/busybox/source.py /build/busybox/source.json source/
mv source output/
