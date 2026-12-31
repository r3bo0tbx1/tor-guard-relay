#!/usr/bin/env python3
"""Enroll this host's local Docker engine without starting a timer or submitting data."""
import argparse
import getpass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import warnings

HERE = Path(__file__).resolve().parent
RELEASE = HERE.parent / 'release'
sys.path.insert(0, str(RELEASE))
from github_inventory import validate_enrollment, validate_repository

OWNER = 'r3bo0tbx1'


def atomic(path, data, mode):
    if path.is_symlink():
        raise ValueError('Refusing to replace a symlink')
    with tempfile.TemporaryDirectory(dir=path.parent) as work:
        new = Path(work) / 'new'
        new.write_bytes(data)
        new.chmod(mode)
        new.replace(path)


def encrypt_credential(path, data):
    with tempfile.TemporaryDirectory(dir=path.parent) as work:
        new = Path(work) / 'encrypted'
        subprocess.run(['systemd-creds', 'encrypt', '--with-key=host', '--name=' + path.stem,
                        '-', str(new)], input=data, check=True, capture_output=True, timeout=30)
        new.chmod(0o600)
        new.replace(path)


def read_enrollment(path):
    result = subprocess.run(['systemd-creds', 'decrypt', '--name=' + path.stem, str(path), '-'],
                            check=True, capture_output=True, timeout=30)
    return json.loads(result.stdout)


def hidden_input(message):
    if not sys.stdin.isatty():
        raise ValueError('Enroll in an interactive terminal')
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)
        return getpass.getpass(message)


def install(root, slot, report, get_token, rotate=False, *, repository=None):
    if not re.fullmatch(r'(?:0[1-9]|[1-9][0-9])', slot):
        raise ValueError('Choose a two-digit slot from 01 to 99')
    engine = report['engine_id_sha256']
    if (report['owner'] != OWNER or not re.fullmatch('[0-9a-f]{64}', engine)
            or report['relay_containers'] < 1 or not report['protected_image_ids']):
        raise ValueError('No usable relay inventory on the local Docker engine')
    conf = root / 'etc/relay-report'
    lib = root / 'usr/local/lib/relay-inventory'
    units = root / 'etc/systemd/system'
    for path, mode in ((conf, 0o700), (lib, 0o755), (units, 0o755)):
        if path.is_symlink():
            raise ValueError('Refusing a symlinked installation directory')
        path.mkdir(mode=mode, exist_ok=True, parents=True)
        if path.stat().st_uid != os.geteuid() or path.stat().st_mode & 0o022:
            raise ValueError('Unsafe installation directory ownership or permissions')
    conf.chmod(0o700)
    key, config, token = conf / 'signing', conf / 'config.json.cred', conf / 'github.token.cred'
    if any(p.exists() or p.is_symlink() for p in (conf / 'config.json', conf / 'github.token')):
        raise ValueError('Legacy plaintext enrollment found. Review the migration in docs/GITHUB-FLEET.md.')
    if any(p.is_symlink() for p in (key, config, token)):
        raise ValueError('Unsafe enrollment files')
    if token.exists() and not config.exists():
        raise ValueError('Missing enrollment. Review the existing credential before reinstalling.')
    existing = read_enrollment(config) if config.exists() else None
    if repository is None:
        if existing is None:
            repository = hidden_input('Private inventory repository (owner/name): ').strip().lower()
        else:
            repository = existing['github_repository']
    validate_repository(repository, OWNER)
    if not key.exists():
        if config.exists() or key.with_suffix('.pub').exists():
            raise ValueError('Missing signing key. Review enrollment before replacing it.')
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-C', 'relay-inventory',
                        '-N', '', '-f', str(key)], check=True)
    key.chmod(0o600)
    public = subprocess.check_output(['ssh-keygen', '-y', '-P', '', '-f', str(key)], text=True)
    row = {'slot': slot, 'github_repository': repository, 'engine_id_sha256': engine,
           'public_key': ' '.join(public.split()[:2])}
    if not row['public_key'].startswith('ssh-ed25519 '):
        raise ValueError('A dedicated Ed25519 key is required')
    validate_enrollment(row, OWNER)
    if config.exists() and existing != row:
        raise ValueError('Enrollment changed. Review repository, Docker engine and key before reinstalling.')
    if rotate or not token.exists():
        value = get_token().strip()
        if not re.fullmatch(r'github_pat_[A-Za-z0-9_]+', value):
            raise ValueError('A fine-grained GitHub token is required')
        if existing is None:
            encrypt_credential(config, (json.dumps(row) + '\n').encode())
        encrypt_credential(token, (value + '\n').encode())
    token.chmod(0o600)
    config.chmod(0o600)
    for source in (HERE / 'relay-image-protection.py', RELEASE / 'fleet_reports.py', RELEASE / 'github_inventory.py'):
        atomic(lib / source.name, source.read_bytes(), 0o644)
    for name in ('relay-inventory.service', 'relay-inventory.timer'):
        atomic(units / name, (HERE / 'systemd' / name).read_bytes(), 0o644)


def prompt():
    return hidden_input('Fine-grained token for this inventory repository only: ')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--slot', required=True, help='Two-digit enrollment slot starting at 01')
    parser.add_argument('--rotate-token', action='store_true')
    args = parser.parse_args()
    if os.geteuid() != 0 or not Path('/run/systemd/system').is_dir():
        raise SystemExit('Use sudo on the intended Linux systemd Docker host.')
    os.environ['PATH'] = '/usr/local/bin:/usr/bin:/bin'
    os.environ.pop('SYSTEMD_CREDENTIAL_SECRET', None)
    if not all(shutil.which(tool) for tool in ('docker', 'ssh-keygen', 'systemctl', 'systemd-creds', 'bash')):
        raise SystemExit('Install Docker CLI, OpenSSH client, systemd 250+ with systemd-creds and Bash first.')
    os.environ.pop('DOCKER_CONTEXT', None)
    os.environ['DOCKER_HOST'] = 'unix:///var/run/docker.sock'
    os.umask(0o077)
    report = json.loads(subprocess.check_output(['/usr/bin/python3', '-IB', str(HERE / 'relay-image-protection.py'),
                                                '--owner', OWNER], timeout=180))
    try:
        install(Path('/'), args.slot, report, prompt, args.rotate_token)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    except (getpass.GetPassWarning, subprocess.SubprocessError):
        raise SystemExit('Enrollment failed. Check the terminal, signing key and systemd credentials.') from None
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    print('Enrollment saved. Follow docs/GITHUB-FLEET.md to retrieve the private roster entry.')
    print('First run: sudo systemctl start relay-inventory.service')
    print('After verifying inventory.json: sudo systemctl enable --now relay-inventory.timer')


if __name__ == '__main__':
    main()
