"""Sign Docker inventories and derive temporary protection from the enrolled fleet."""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

import github_inventory as github
NAMESPACE = 'tor-guard-relay-fleet-v1'
LIMIT = 65536
MAX_REPORT_AGE = timedelta(hours=12)


def canonical(report):
    return json.dumps(report, sort_keys=True, separators=(',', ':')).encode()


def sign(report, key):
    result = subprocess.run(['ssh-keygen', '-Y', 'sign', '-n', NAMESPACE, '-f', str(key)],
                            input=canonical(report), capture_output=True, check=True, timeout=15)
    return {'report': report, 'signature': result.stdout.decode('ascii')}


def verify(envelope, engine, public_key):
    report = envelope['report']
    if report['engine_id_sha256'] != engine or not re.fullmatch('[0-9a-f]{64}', engine):
        raise ValueError('Unexpected Docker engine')
    if not re.fullmatch(r'ssh-ed25519 [A-Za-z0-9+/]{68}', public_key):
        raise ValueError('Expected an Ed25519 public key without a comment')
    with tempfile.TemporaryDirectory() as tmp:
        allowed, signature = Path(tmp) / 'allowed', Path(tmp) / 'signature'
        allowed.write_text(f'{engine} {public_key}\n', encoding='ascii')
        signature.write_text(envelope['signature'], encoding='ascii')
        subprocess.run(['ssh-keygen', '-Y', 'verify', '-n', NAMESPACE, '-f', str(allowed),
                        '-I', engine, '-s', str(signature)], input=canonical(report),
                       capture_output=True, check=True, timeout=15)
    return report


def transfer(endpoint, data=None):
    url = urlsplit(endpoint['url'])
    token = endpoint['token']
    if (url.scheme != 'https' or not url.hostname or url.username is not None or url.fragment
            or not token or not url.path or url.query):
        raise ValueError('Expected a private HTTPS endpoint and bearer credential')
    if data is not None and len(data) > LIMIT:
        raise ValueError('Oversized report')
    conn = http.client.HTTPSConnection(url.hostname, url.port, timeout=15)
    try:
        conn.request('GET' if data is None else 'PUT', url.path, body=data,
                     headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json',
                              'Cache-Control': 'no-store'})
        response = conn.getresponse()
        if data is not None:
            if response.status not in (200, 201, 204):
                raise ValueError('Inventory upload failed')
            return
        if response.status != 200:
            raise ValueError('Inventory download failed')
        raw = response.read(LIMIT + 1)
        if len(raw) > LIMIT:
            raise ValueError('Oversized report')
        return json.loads(raw)
    finally:
        conn.close()


def send_github(report, endpoint, key, token_path):
    github.validate_enrollment(endpoint, report['owner'])
    if any(path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077 for path in (key, token_path)):
        raise ValueError('Private files must be owner-only')
    if (report['schema'] != 1 or report['relay_containers'] < 1 or not report['protected_image_ids']
            or report['deployment_review_complete'] is not False):
        raise ValueError('Refusing to replace a report with an empty or invalid inventory')
    fields = {'schema', 'owner', 'observed_at', 'engine_id_sha256', 'relay_containers',
              'protected_digests', 'protected_image_ids', 'deployment_review_complete'}
    if set(report) - {'scope'} != fields:
        raise ValueError('Unexpected fields in Docker inventory')
    report = {name: report[name] for name in fields}
    engine, public = endpoint['engine_id_sha256'], endpoint['public_key']
    envelope = sign(report, key)
    verify(envelope, engine, public)

    def check_previous(previous):
        old = verify(previous, engine, public)
        if previous != envelope and old['observed_at'] >= report['observed_at']:
            raise ValueError('Refusing to replace a newer report')

    github.write(endpoint['github_repository'], report['owner'], token_path.read_text().strip(),
                 envelope, check_previous)


def collect(roster, expected, owner, reader):
    if not isinstance(roster, list) or type(expected) is not int or expected < 1 or len(roster) != expected:
        raise ValueError('Incomplete engine roster')
    use_github = any('github_repository' in row for row in roster)
    if use_github:
        for row in roster:
            github.validate_enrollment(row, owner)
        if {row['slot'] for row in roster} != {f'{n:02d}' for n in range(1, expected + 1)}:
            raise ValueError('Incomplete GitHub slot coverage')
    location = 'github_repository' if use_github else 'url'
    for field in ('engine_id_sha256', 'public_key', location):
        if len({row[field] for row in roster}) != expected:
            raise ValueError('Duplicate enrollment')
    reports = []
    for row in roster:
        if use_github:
            envelope, _ = github.read(row[location], owner, reader)
        else:
            envelope = transfer(row)
        reports.append(verify(envelope, row['engine_id_sha256'], row['public_key']))
    return reports


def prepare(policy, reports, expected, owner, now, *, preview_only):
    spec = importlib.util.spec_from_file_location('review', Path(__file__).with_name('review-fleet-protection.py'))
    review = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(review)
    return review.prepare(policy, reports, expected, not preview_only, owner, now, preview_only=preview_only)


def preview(policy, roster, expected, owner, now):
    reports = collect(roster, expected, owner, os.environ.get('RELAY_FLEET_READ_TOKEN'))
    return prepare(policy, reports, expected, owner, now, preview_only=True)


class FleetGuard:
    """Only private GitHub enrollments may authorize retention. Never export raw reports."""

    def __init__(self, policy, owner):
        self.base = policy
        self.owner = owner
        self.reader = os.environ.pop('RELAY_FLEET_READ_TOKEN', '')
        raw = os.environ.pop('RELAY_FLEET_ROSTER', '')
        count = os.environ.get('RELAY_FLEET_ENGINE_COUNT', '')
        self.enabled = os.environ.get('RELAY_RETENTION_ENABLED') == 'true'
        if not self.reader or not raw or not re.fullmatch('[1-9][0-9]?', count):
            raise ValueError('Signed fleet coverage requires the reader, roster and independent engine count')
        self.expected = int(count)
        try:
            self.roster = json.loads(raw)
            for entry in self.roster:
                github.validate_enrollment(entry, owner)
        except (ValueError, TypeError, KeyError):
            raise ValueError('Invalid private GitHub fleet roster') from None

    def snapshot(self, now):
        try:
            reports = collect(self.roster, self.expected, self.owner, self.reader)
            result = prepare(self.base, reports, self.expected, self.owner, now, preview_only=False)
        except Exception:
            raise ValueError('Signed fleet verification failed. Check repository access, identities and freshness.') from None
        oldest = datetime.fromisoformat(result['deployment_reviewed_at'].replace('Z', '+00:00'))
        if now - oldest > MAX_REPORT_AGE:
            raise ValueError('Fleet report older than 12 hours. Check the reporting timers.')
        result['deletion_paused'] = self.base.get('deletion_paused') is not False or not self.enabled
        result['fleet_revision'] = hashlib.sha256(canonical([self.roster, reports])).hexdigest()
        return result

    def recheck(self, expected, now):
        if self.snapshot(now) != expected:
            raise ValueError('Signed fleet changed. Generate a fresh plan before removal.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    send = commands.add_parser('send')
    send.add_argument('--key', type=Path, required=True)
    send.add_argument('--endpoint', type=Path, required=True)
    send.add_argument('--token-file', type=Path, help='Owner-only GitHub inventory writer credential')
    plan = commands.add_parser('preview')
    plan.add_argument('--expected', type=int, required=True)
    plan.add_argument('--owner', required=True)
    plan.add_argument('--policy', type=Path, required=True)
    plan.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.action == 'send':
        report = json.load(sys.stdin)
        endpoint = json.loads(args.endpoint.read_text())
        if args.token_file:
            send_github(report, endpoint, args.key, args.token_file)
        else:
            transfer(endpoint, canonical(sign(report, args.key)))
        print('Signed engine inventory submitted.')
        return
    result = preview(json.loads(args.policy.read_text()), json.loads(os.environ['RELAY_FLEET_ROSTER']),
                     args.expected, args.owner.lower(), datetime.now(timezone.utc))
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(result, stream)
    message = "Verified all enrolled engine reports. Preview only. Deletion remains paused."
    print(message)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as stream:
            stream.write(f"## 🛡️ Fleet coverage\n\n{message}\n\nOldest observation (UTC) \x60{result['deployment_reviewed_at']}\x60\n\n")


if __name__ == '__main__':
    try:
        main()
    except github.InventoryError as error:
        raise SystemExit(str(error)) from None
    except Exception:
        raise SystemExit('Fleet evidence unavailable or invalid. Check enrollment, signatures and freshness.') from None
