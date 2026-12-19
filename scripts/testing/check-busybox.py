#!/usr/bin/env python3
"""Check signed Alpine package availability without running target binaries."""
import argparse
import importlib.util
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
ARCHES = {'arm64': 'aarch64', 'amd64': 'x86_64'}
spec = importlib.util.spec_from_file_location('busybox_source', ROOT / 'build/busybox/source.py')
source = importlib.util.module_from_spec(spec)
spec.loader.exec_module(source)
PACKAGES = source.PACKAGES


def probe(text, arch, watch=False):
    # Accept only the runtime base and constraints used by our two Dockerfiles.
    runtime = text.rsplit('\nFROM ', 1)[-1]
    base = runtime.splitlines()[0]
    if not re.fullmatch(r'alpine:(?:edge|\d+\.\d+\.\d+@sha256:[0-9a-f]{64})', base):
        raise ValueError('Unrecognized Alpine runtime base')
    floors = re.findall(r"'(busybox|busybox-binsh|ssl_client)>=(\d+\.\d+\.\d+-r\d+)'", runtime)
    if sorted(floors) != sorted((name, source.MINIMUM) for name in PACKAGES):
        raise ValueError('Expected one runtime constraint per BusyBox package')
    requirements = ' '.join(f"'{name}>={version}'" for name, version in floors)
    if watch:
        requirements = ' '.join(PACKAGES)
    # Use the target's trusted keys and repositories with the host's native apk.
    return f"""FROM {base} AS target
FROM --platform=$BUILDPLATFORM {base} AS packages
COPY --from=target /etc/apk/keys/ /probe/etc/apk/keys/
COPY --from=target /etc/apk/repositories /probe/etc/apk/repositories
RUN sed -i 's/http:/https:/g' /probe/etc/apk/repositories \\
 && apk --root /probe --arch {ARCHES[arch]} add --initdb --no-cache --no-scripts {requirements}
""" + ("FROM scratch\nCOPY --from=packages /probe/lib/apk/db/installed /installed\n" if watch else "")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--arch', choices=ARCHES, default='arm64')
    parser.add_argument('--watch', action='store_true', help='Report Alpine readiness and reviewed exceptions')
    args = parser.parse_args()
    arch = args.arch
    data = source.lock()
    report = []
    needs_fallback = False
    newer_recipe = False
    cli = (os.getenv('DOCKER') or (shutil.which('docker.exe') if os.getenv('WSL_DISTRO_NAME') else None)
           or 'docker')
    blocked = []
    for variant, filename in (('stable', 'Dockerfile'), ('edge', 'Dockerfile.edge')):
        dockerfile = probe((ROOT / filename).read_text(encoding='utf-8'), arch, args.watch)
        print(f'Checking {variant}/{arch} against fresh Alpine indexes...', flush=True)
        with tempfile.TemporaryDirectory() as directory:
            destination = 'type=local,dest=' + directory if args.watch else 'type=cacheonly'
            if args.watch and cli.endswith('.exe') and os.getenv('WSL_DISTRO_NAME'):
                destination = 'type=local,dest=' + subprocess.check_output(['wslpath', '-w', directory], text=True).strip()
            result = subprocess.run([cli, 'buildx', 'build', '--platform', 'linux/' + arch,
                                     '--no-cache', '--progress=plain', '--output=' + destination, '-'],
                                    input=dockerfile, text=True)
            if result.returncode:
                blocked.append(variant)
            elif args.watch:
                installed = source.packages((Path(directory) / 'installed').read_text())
                old = source.select(data, ARCHES[arch], installed)
                needs_fallback |= old is not None
                newer_recipe |= source.version(installed['busybox']) > source.version(data['version'])
                route = f"reviewed build {data['version']} required" if old else 'official packages ready'
                report.append(f"- {variant}/{arch} · Alpine {installed['busybox']} · {route}")
    if blocked:
        raise SystemExit(f'{arch} package check failed for {", ".join(blocked)}. See apk or Docker errors above.')
    if args.watch:
        if newer_recipe and any(data['approved_from'].values()):
            report.append('::notice::Alpine ships a newer BusyBox revision. Review the active fallback recipe.')
        if data['approved_from'].get(ARCHES[arch]) and not needs_fallback:
            report.append('::notice::Both variants can retire this BusyBox exception after native validation.')
        summary = '## 📦 BusyBox availability\n\n' + '\n'.join(report)
        print(summary)
        if os.getenv('GITHUB_STEP_SUMMARY'):
            with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as output:
                print(summary, file=output)
        return
    print(f'Both {arch} package checks passed. Run native image validation before merging.')


if __name__ == '__main__':
    main()
