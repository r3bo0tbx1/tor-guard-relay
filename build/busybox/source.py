#!/usr/bin/env python3
"""Resolve the reviewed Alpine BusyBox exception and verify all build inputs."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import urllib.request

ROOT = Path(__file__).resolve().parent
PACKAGES = ('busybox', 'busybox-binsh', 'ssl_client')
MINIMUM = '1.38.0-r13'


def version(value):
    match = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)-r(\d+)', value)
    if not match:
        raise ValueError('Expected a stable Alpine BusyBox revision')
    return tuple(map(int, match.groups()))


def lock():
    data = json.loads((ROOT / 'source.json').read_text())
    for key, size in [('aports_commit', 40), ('recipe_sha256', 64), ('source_sha256', 64)]:
        if not re.fullmatch('[a-f0-9]{%d}' % size, data[key]):
            raise ValueError('Invalid BusyBox pin: ' + key)
    if version(data['version']) < version(MINIMUM):
        raise ValueError('BusyBox recipe below security minimum')
    for arch, previous in data['approved_from'].items():
        if arch not in ('aarch64', 'x86_64') or not isinstance(previous, list):
            raise ValueError('Invalid BusyBox approval')
        for old in previous:
            if version(old) >= version(MINIMUM) or version(old)[:3] != version(data['version'])[:3]:
                raise ValueError('Only older revisions of the same BusyBox release are eligible')
    return data


def select(data, arch, installed):
    if set(installed) != set(PACKAGES) or len(set(installed.values())) != 1:
        raise ValueError('Incomplete or inconsistent Alpine BusyBox packages')
    current = installed['busybox']
    if version(current) >= version(MINIMUM):
        return None
    if current not in data['approved_from'].get(arch, []):
        raise ValueError(f'No reviewed BusyBox fallback for {arch} at {current}')
    return current


def download(url, digest, path):
    with urllib.request.urlopen(url, timeout=120) as response:
        body = response.read(16 * 1024 * 1024 + 1)
    if len(body) > 16 * 1024 * 1024 or hashlib.sha256(body).hexdigest() != digest:
        raise ValueError('BusyBox source checksum mismatch: ' + path.name)
    path.write_bytes(body)


def fetch(data, directory):
    commit = data['aports_commit']
    name = 'busybox-' + data['version'].split('-')[0] + '.tar.bz2'
    download(f'https://gitlab.alpinelinux.org/alpine/aports/-/archive/{commit}/aports-{commit}.tar.gz?path=main/busybox',
             data['recipe_sha256'], directory / 'aports.tar.gz')
    download('https://busybox.net/downloads/' + name, data['source_sha256'], directory / name)
    (directory / 'version').write_text(data['version'] + '\n')


def packages(database):
    installed = {}
    for record in database.split('\n\n'):
        fields = dict(line.split(':', 1) for line in record.splitlines() if line.startswith(('P:', 'V:')))
        if fields.get('P') in PACKAGES:
            installed[fields['P']] = fields['V']
    return installed


def main():
    data = lock()
    arch = subprocess.check_output(['apk', '--print-arch'], text=True).strip()
    installed = packages(Path('/lib/apk/db/installed').read_text())
    old = select(data, arch, installed)
    Path('output').mkdir()
    if old is None:
        print('Using signed Alpine BusyBox packages', installed)
        return
    print(f'Building reviewed BusyBox {data["version"]} for {arch} (Alpine has {old})')
    directory = Path('source')
    directory.mkdir()
    fetch(data, directory)
    (directory / 'previous').write_text(old + '\n')


if __name__ == '__main__':
    main()
