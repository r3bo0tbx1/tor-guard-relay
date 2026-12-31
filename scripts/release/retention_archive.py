"""Keep verified publication identities across Actions artifact expiry."""
import hashlib
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess as sp

from registry_tools import ARCHES, VARIANTS, public_tags

TASK = 'registry-evidence'
DIGEST = re.compile(r'sha256:[0-9a-f]{64}')


def fingerprint(entry):
    raw = json.dumps(entry, sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(raw).hexdigest()


def validate(entry, repository):
    hub = repository.split('/')[0].lower() + '/onion-relay'
    if (set(entry) != {'run_id', 'source', 'audit_run', 'published_at', 'rows'}
            or any(type(entry[k]) is not int or entry[k] <= 0 for k in ('run_id', 'audit_run'))
            or not re.fullmatch(r'[a-f0-9]{40}', entry['source'])
            or not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ', entry['published_at'])):
        raise ValueError('Invalid publication provenance')
    datetime.strptime(entry['published_at'], '%Y-%m-%dT%H:%M:%SZ')
    rows = entry['rows']
    expected = {(registry, variant) for registry in (hub, 'ghcr.io/' + hub) for variant in VARIANTS}
    if len(rows) != 4 or {(row['registry'], row['variant']) for row in rows} != expected:
        raise ValueError('Publication must cover both registries and variants')
    versions = {row['tags'][0] for row in rows if row['variant'] == 'stable'}
    if len(versions) != 1:
        raise ValueError('Publication version mismatch')
    version, = versions
    for row in rows:
        if (set(row) != {'registry', 'variant', 'tags', 'index_digest', 'architectures', 'image_ids'}
                or not DIGEST.fullmatch(row['index_digest'])
                or row['tags'] != public_tags(row['registry'], version, row['variant'])):
            raise ValueError('Invalid publication row')
        for key in ('architectures', 'image_ids'):
            if (set(row[key]) != set(ARCHES) or len(set(row[key].values())) != len(ARCHES)
                    or not all(DIGEST.fullmatch(d) for d in row[key].values())):
                raise ValueError('Incomplete publication identities')


def publication(repository, run, audit, rows):
    result = {'run_id': run['id'], 'source': run['head_sha'], 'audit_run': audit['id'],
              'published_at': run['updated_at'],
              'rows': [{k: v for k, v in row.items() if k != 'inspected_image_ids'} for row in rows]}
    validate(result, repository)
    return result


def records(repository):
    path = f'repos/{repository}/deployments?environment={TASK}&task={TASK}&per_page=100'
    pages = json.loads(sp.check_output(['gh', 'api', '--paginate', '--slurp', path], text=True))
    archive = {}
    for page in pages:
        for record in page:
            payload = record['payload']
            entry = payload['publication']
            validate(entry, repository)
            if (record['environment'] != TASK or record['task'] != TASK or record['sha'] != entry['source']
                    or record['creator']['login'] != 'github-actions[bot]' or payload['schema'] != 1
                    or payload['sha256'] != fingerprint(entry) or entry['run_id'] in archive):
                raise ValueError('Untrusted, inconsistent or duplicate publication record')
            archive[entry['run_id']] = entry
    return archive


def remember(repository, entries):
    if len({entry['run_id'] for entry in entries}) != len(entries):
        raise ValueError('Duplicate publication in preview')
    existing = records(repository)
    for entry in entries:
        validate(entry, repository)
        previous = existing.get(entry['run_id'])
        if previous and previous != entry:
            raise ValueError('Publication evidence changed. Reconcile before continuing.')
    for entry in entries:
        if entry['run_id'] in existing:
            continue
        body = {'ref': entry['source'], 'task': TASK, 'environment': TASK, 'production_environment': False,
                'auto_merge': False, 'required_contexts': [], 'transient_environment': False,
                'description': f"Verified container publication {entry['run_id']}",
                'payload': {'schema': 1, 'publication': entry, 'sha256': fingerprint(entry)}}
        path = f'repos/{repository}/deployments'
        created = json.loads(sp.check_output(['gh', 'api', '-X', 'POST', path, '--input', '-'],
                                              input=json.dumps(body), text=True))
        if created['sha'] != entry['source'] or created['payload'] != body['payload']:
            raise ValueError('Failed to confirm stored publication record')
        sp.run(['gh', 'api', '-X', 'POST', f"{path}/{created['id']}/statuses", '--input', '-'],
               input=json.dumps({'state': 'success', 'auto_inactive': False,
                                 'description': 'Publication identities archived'}), text=True,
               stdout=sp.DEVNULL, check=True)
        existing[entry['run_id']] = entry


if __name__ == '__main__':
    if (os.environ.get('GITHUB_ACTIONS') != 'true' or os.environ.get('GITHUB_EVENT_NAME') != 'schedule'
            or os.environ.get('GITHUB_REF') != 'refs/heads/main'):
        raise SystemExit('Only the scheduled main preview may archive publication evidence')
    source = Path(os.environ['RUNNER_TEMP']) / 'retention-preview' / 'retention-builds.json'
    remember(os.environ['GITHUB_REPOSITORY'], json.loads(source.read_text())['publications'])
