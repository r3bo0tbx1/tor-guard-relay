#!/usr/bin/env python3
"""Reject source/metadata pin drift, inconsistent builders and Tor floors."""
from pathlib import Path
import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import time


def stable_pin(text):
    stages = re.findall(r'^FROM alpine:(.*)$', text, re.M)
    if len(stages) != 2 or stages[0] != stages[1] + ' AS build-tools':
        raise ValueError('Dockerfile: expected identical Alpine tag and SHA256 pins in both stages')
    pin = re.fullmatch(r'(\d+\.\d+\.\d+)@(sha256:[a-f0-9]{64})', stages[1])
    if not pin:
        raise ValueError('Dockerfile: expected a stable Alpine tag pinned by SHA256')
    labels = re.findall(r'org\.opencontainers\.image\.base\.name="([^"]+)"', text)
    if labels != ['docker.io/library/alpine:' + pin[1]]:
        raise ValueError('Dockerfile: Alpine OCI base label differs from the pinned version')
    return pin.groups()


def verify_alpine_index(version, digest):
    image = 'docker.io/library/alpine:' + version
    cli = os.getenv('DOCKER') or (shutil.which('docker.exe') if os.getenv('WSL_DISTRO_NAME') else None) or 'docker'
    for attempt in range(3):
        try:
            raw = subprocess.check_output(
                [cli, 'buildx', 'imagetools', 'inspect', '--raw', image], timeout=60)
            break
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)
    actual = 'sha256:' + hashlib.sha256(raw).hexdigest()
    if digest != actual:
        raise ValueError(f'{image}: pinned {digest}, Docker Hub returned {actual}. Refresh both FROM pins.')
    platforms = [entry.get('platform', {}) for entry in json.loads(raw).get('manifests', [])]
    arches = {p.get('architecture') for p in platforms if p.get('os') == 'linux'}
    if not {'amd64', 'arm64'} <= arches:
        raise ValueError(f'{image}: expected a Linux AMD64 and ARM64 image index')
    print(f'Validated {image}@{digest} for linux/amd64 and linux/arm64')


def inspect_pins(root, *, verify_alpine=False, base=None):
    revisions = []
    builders = []
    spec = importlib.util.spec_from_file_location('tor_source', root / 'build/tor/source.py')
    source = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(source)
    tor_source = source.load_lock(root / 'build/tor/source.json')
    for name in ('Dockerfile', 'Dockerfile.edge'):
        text = (root / name).read_text(encoding='utf-8')
        pins = re.findall(r'^ARG LYREBIRD_REVISION=(\S+)$', text, re.M)
        if len(pins) != 2 or any(not re.fullmatch(r'[a-f0-9]{40}', pin) for pin in pins):
            raise ValueError(f'{name}: expected two complete Lyrebird commit pins')
        revisions.extend(pins)
        builder = re.search(r'^FROM --platform=\$BUILDPLATFORM (golang:[^\s]+@sha256:[a-f0-9]{64}) AS builder$', text, re.M)
        if not builder:
            raise ValueError(f'{name}: pinned native Go builder missing')
        builders.append(builder[1])
        if name == 'Dockerfile':
            pin = stable_pin(text)
        else:
            bases = re.findall(r'^FROM (alpine:\S+)(?: AS (?:tor-builder|build-tools))?$', text, re.M)
            if len(bases) != 2 or len(set(bases)) != 1:
                raise ValueError(f'{name}: Tor builder and runtime Alpine bases differ')
        if ('COPY build/tor/ /build/tor/' not in text or 'RUN sh /build/tor/build.sh' not in text
                or 'COPY --from=tor-builder /home/build/output/ /tmp/tor-package/' not in text
                or 'apk add --no-cache /tmp/tor-package/tor-*.apk' not in text
                or 'TOR_MIN_VERSION=' in text or '"tor>=' in text):
            raise ValueError(f'{name}: expected the authenticated Tor source-package build')
    if len(set(revisions)) != 1:
        raise ValueError('Lyrebird source/metadata pins differ between stages or variants')
    if len(set(builders)) != 1:
        raise ValueError('Go builder pins differ between variants')
    if verify_alpine:
        previous = subprocess.check_output(
            ['git', 'show', '--end-of-options', base + ':Dockerfile'], cwd=root, text=True) if base else None
        if previous is None or stable_pin(previous) != pin:
            verify_alpine_index(*pin)
    return {'lyrebird_revision': revisions[0], 'go_builder': builders[0],
            'tor_min_version': tor_source['version'], 'tor_source_sha256': tor_source['sha256']}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--verify-alpine', action='store_true', help='Check the stable pin against Docker Hub')
    parser.add_argument('--base', help='Skip registry lookup when the base commit has the same Alpine pin')
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    print(inspect_pins(root, verify_alpine=args.verify_alpine, base=args.base))
