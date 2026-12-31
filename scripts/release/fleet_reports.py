"""Sign outbound Docker inventories and verify the enrolled fleet for a paused preview."""
import argparse
from datetime import datetime, timezone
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

SPEC = importlib.util.spec_from_file_location('review', Path(__file__).with_name('review-fleet-protection.py'))
review = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(review)
NAMESPACE = 'tor-guard-relay-fleet-v1'
LIMIT = 65536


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


def preview(policy, roster, expected, owner, now):
    if policy.get('deletion_paused') is not True:
        raise ValueError('Fleet preview requires the migration pause')
    if not isinstance(roster, list) or expected < 1 or len(roster) != expected:
        raise ValueError('Incomplete engine roster')
    for field in ('engine_id_sha256', 'public_key', 'url'):
        if len({row[field] for row in roster}) != expected:
            raise ValueError('Duplicate enrollment')
    reports = [verify(transfer(row), row['engine_id_sha256'], row['public_key']) for row in roster]
    return review.prepare(policy, reports, expected, False, owner, now, preview_only=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    send = commands.add_parser('send')
    send.add_argument('--key', type=Path, required=True)
    send.add_argument('--endpoint', type=Path, required=True)
    plan = commands.add_parser('preview')
    plan.add_argument('--expected', type=int, required=True)
    plan.add_argument('--owner', required=True)
    plan.add_argument('--policy', type=Path, required=True)
    plan.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.action == 'send':
        report = json.load(sys.stdin)
        transfer(json.loads(args.endpoint.read_text()), canonical(sign(report, args.key)))
        print('Signed engine inventory submitted.')
        return
    result = preview(json.loads(args.policy.read_text()), json.loads(os.environ['RELAY_FLEET_ROSTER']),
                     args.expected, args.owner.lower(), datetime.now(timezone.utc))
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(result, stream)
    message = f"Verified {args.expected} signed engine reports. Preview only. Deletion remains paused."
    print(message)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as stream:
            stream.write(f"## 🛡️ Fleet coverage\n\n{message}\n\nOldest observation (UTC) \x60{result['deployment_reviewed_at']}\x60\n\n")


if __name__ == '__main__':
    try:
        main()
    except Exception:
        raise SystemExit('Fleet evidence unavailable or invalid. Check enrollment, signatures and freshness.') from None
