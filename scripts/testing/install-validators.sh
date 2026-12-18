#!/bin/sh
# Use only Ubuntu's signed archives. Unrelated runner vendor feeds can fail.
set -eu

case "$1" in
    source) set -- age shellcheck python3-yaml ;;
    recovery) set -- age ;;
    *) echo 'Expected source or recovery' >&2; exit 2 ;;
esac

sources=/etc/apt/sources.list.d/ubuntu.sources
if [ ! -s "$sources" ]; then
    sources=/etc/apt/sources.list
    test -s "$sources"
fi

ubuntu_apt() {
    sudo apt-get -o Dir::Etc::sourcelist="$sources" -o Dir::Etc::sourceparts=- \
        -o Acquire::Retries=3 "$@"
}

ubuntu_apt update --error-on=any
ubuntu_apt install -y --no-install-recommends "$@"
command -v age
command -v age-keygen
