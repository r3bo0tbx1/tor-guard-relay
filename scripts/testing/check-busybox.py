#!/usr/bin/env python3
"""Check signed Alpine package availability without running target binaries."""
import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[2]
ARCHES = {'arm64': 'aarch64', 'amd64': 'x86_64'}
PACKAGES = ('busybox', 'busybox-binsh', 'ssl_client')


def probe(text, arch):
    # Accept only the runtime base and constraints used by our two Dockerfiles.
    runtime = text.rsplit('\nFROM ', 1)[-1]
    base = runtime.splitlines()[0]
    if not re.fullmatch(r'alpine:(?:edge|\d+\.\d+\.\d+@sha256:[0-9a-f]{64})', base):
        raise ValueError('Unrecognized Alpine runtime base')
    floors = re.findall(r"'(busybox|busybox-binsh|ssl_client)>=(\d+\.\d+\.\d+-r\d+)'", runtime)
    if sorted(name for name, _ in floors) != sorted(PACKAGES):
        raise ValueError('Expected one runtime constraint per BusyBox package')
    requirements = ' '.join(f"'{name}>={version}'" for name, version in floors)
    # Use the target's trusted keys and repositories with the host's native apk.
    return f"""FROM {base} AS target
FROM --platform=$BUILDPLATFORM {base}
COPY --from=target /etc/apk/keys/ /probe/etc/apk/keys/
COPY --from=target /etc/apk/repositories /probe/etc/apk/repositories
RUN sed -i 's/http:/https:/g' /probe/etc/apk/repositories \\
 && apk --root /probe --arch {ARCHES[arch]} add --initdb --no-cache --no-scripts {requirements}
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--arch', choices=ARCHES, default='arm64')
    arch = parser.parse_args().arch
    cli = (os.getenv('DOCKER') or (shutil.which('docker.exe') if os.getenv('WSL_DISTRO_NAME') else None)
           or 'docker')
    blocked = []
    for variant, filename in (('stable', 'Dockerfile'), ('edge', 'Dockerfile.edge')):
        dockerfile = probe((ROOT / filename).read_text(encoding='utf-8'), arch)
        print(f'Checking {variant}/{arch} against fresh Alpine indexes...', flush=True)
        result = subprocess.run([cli, 'buildx', 'build', '--platform', 'linux/' + arch,
                                 '--no-cache', '--progress=plain', '--output=type=cacheonly', '-'],
                                input=dockerfile, text=True)
        if result.returncode:
            blocked.append(variant)
    if blocked:
        raise SystemExit(f'{arch} package check failed for {", ".join(blocked)}. See apk or Docker errors above.')
    print(f'Both {arch} package checks passed. Run native image validation before merging.')


if __name__ == '__main__':
    main()
