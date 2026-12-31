"""GitHub Contents storage for one private inventory per enrolled engine."""
import base64
import http.client
import json
import re

LIMIT = 65536
FILE = 'inventory.json'


class InventoryError(ValueError):
    """Fixed diagnostics safe to show in Actions or the system journal."""


def validate_repository(repository, owner):
    if (not re.fullmatch(r'[a-z0-9-]+', owner) or not isinstance(repository, str)
            or not re.fullmatch(re.escape(owner) + r'/[a-z0-9][a-z0-9._-]{0,99}', repository)
            or repository.endswith(('.git', '.')) or repository == owner + '/tor-guard-relay'):
        raise ValueError('Unexpected inventory repository')


def validate_enrollment(row, owner):
    if (set(row) != {'slot', 'github_repository', 'engine_id_sha256', 'public_key'}
            or not re.fullmatch(r'(?:0[1-9]|[1-9][0-9])', row['slot'])):
        raise ValueError('Invalid GitHub enrollment')
    validate_repository(row['github_repository'], owner)


def request(path, token, payload=None, *, allow_missing=False):
    if not token or not re.fullmatch(r'[A-Za-z0-9_]+', token):
        raise ValueError('Inventory credential unavailable')
    headers = {'Accept': 'application/vnd.github+json', 'Authorization': 'Bearer ' + token,
               'User-Agent': 'tor-guard-relay-inventory', 'X-GitHub-Api-Version': '2026-03-10',
               'Content-Type': 'application/json', 'Cache-Control': 'no-store'}
    conn = http.client.HTTPSConnection('api.github.com', timeout=20)
    try:
        conn.request('GET' if payload is None else 'PUT', path, headers=headers,
                     body=None if payload is None else json.dumps(payload).encode())
        response = conn.getresponse()
        if response.status == 404 and allow_missing and payload is None:
            return None
        if response.status not in ((200,) if payload is None else (200, 201)):
            raise InventoryError(f'GitHub inventory request rejected (HTTP {response.status}). '
                                 'Check access, repository settings and concurrent updates.')
        raw = response.read(3 * LIMIT + 1)
        if len(raw) > 3 * LIMIT:
            raise ValueError('Oversized GitHub response')
        return json.loads(raw)
    finally:
        conn.close()


def read(repository, owner, token, *, allow_missing=False):
    validate_repository(repository, owner)
    path = '/repos/' + repository
    metadata = request(path, token)
    if (metadata['private'] is not True or metadata['visibility'] != 'private'
            or metadata['full_name'].lower() != repository or metadata['default_branch'] != 'main'
            or metadata['archived'] or metadata['fork']):
        raise InventoryError('Expected an active private inventory repository on main')
    item = request(f'{path}/contents/{FILE}?ref=main', token, allow_missing=allow_missing)
    if item is None:
        if not allow_missing:
            raise ValueError('Missing inventory')
        return None, None
    if (item['path'] != FILE or item['type'] != 'file' or item['encoding'] != 'base64'
            or not re.fullmatch('[0-9a-f]{40}', item['sha'])):
        raise ValueError('Unexpected GitHub inventory object')
    raw = base64.b64decode(''.join(item['content'].splitlines()), validate=True)
    if not raw or len(raw) > LIMIT or item['size'] != len(raw):
        raise ValueError('Invalid inventory size')
    return json.loads(raw), item['sha']


def write(repository, owner, token, envelope, check_previous):
    raw = json.dumps(envelope, sort_keys=True, separators=(',', ':')).encode()
    if len(raw) > LIMIT:
        raise ValueError('Oversized inventory')
    previous, sha = read(repository, owner, token, allow_missing=True)
    identity = {'name': 'relay-inventory', 'email': 'relay-inventory@example.invalid'}
    body = {'message': '🛡️ chore(inventory): refresh signed image report', 'branch': 'main',
            'content': base64.b64encode(raw).decode('ascii'), 'author': identity, 'committer': identity}
    if sha is not None:
        check_previous(previous)
        if previous == envelope:
            return
        body['sha'] = sha
    result = request(f'/repos/{repository}/contents/{FILE}', token, body)
    stored, current_sha = read(repository, owner, token)
    if stored != envelope or current_sha != result['content']['sha']:
        raise InventoryError('Inventory read-back mismatch. Inspect the private repository before retrying.')
