"""Propose removal of superseded validator pins from trusted main only."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess as sp

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = 'build/renovate/package.json'
LOCK = 'build/renovate/package-lock.json'
RULES = {
    'tar@>=8 <8.2.2': (8, 2, 2),
    'minimatch@>=11 <11.0.25': (11, 0, 25),
    'cacache@20': (21, 0, 2),
}
BRANCH = 'chore/renovate-override-cleanup'
TITLE = '🧹 chore(ci): remove obsolete Renovate validator overrides'


def version(value):
    if isinstance(value, str) and re.fullmatch(r'\d+\.\d+\.\d+', value):
        return tuple(map(int, value.split('.')))
    return ()


def candidates(manifest, lock):
    packages = lock['packages']
    pins = manifest['dependencies']
    validator = packages['node_modules/renovate']
    if (lock['lockfileVersion'] != 3 or pins != packages['']['dependencies']
            or pins['renovate'] != validator['version']):
        raise ValueError('Validator manifest and lockfile disagree')
    matches = []
    for selector, reference in manifest.get('overrides', {}).get('renovate', {}).items():
        name = selector.split('@')[0]
        if selector not in RULES or reference != '$' + name:
            continue
        pin = version(pins[name])
        upstream = version(validator['dependencies'].get(name))
        floor = RULES[selector]
        if (pin and upstream and upstream[0] == pin[0] == floor[0]
                and upstream >= max(pin, floor)
                and packages['node_modules/' + name]['version'] == pins[name]
                and json.dumps(manifest['overrides']).count(json.dumps(reference)) == 1):
            matches.append(selector)
    return sorted(matches)


def check_lock(before, after, manifest):
    if after['packages']['']['dependencies'] != manifest['dependencies']:
        raise ValueError('Regenerated lockfile disagrees with the candidate')
    old = before['packages']
    new = after['packages']
    if old['node_modules/renovate'] != new['node_modules/renovate']:
        raise ValueError('Validator changed during cleanup')
    known = {(path.split('node_modules/')[-1], item['version'], item['resolved'], item['integrity'])
             for path, item in old.items() if path}
    for path, item in new.items():
        if path and (path.split('node_modules/')[-1], item['version'], item['resolved'], item['integrity']) not in known:
            raise ValueError(f'Unexpected package change at {path}')
    for selector in RULES:
        name = selector.split('@')[0]
        if name not in manifest['dependencies']:
            requested = new['node_modules/renovate']['dependencies'].get(name)
            resolved = new.get('node_modules/renovate/node_modules/' + name, new.get('node_modules/' + name, {}))
            if requested and version(requested) and resolved.get('version') != requested:
                raise ValueError(f'Unexpected resolution for {name}')


def digest():
    hashes = [hashlib.sha256((ROOT / path).read_bytes()).digest() for path in (PACKAGE, LOCK)]
    return hashlib.sha256(b''.join(hashes)).hexdigest()


def prepare():
    manifest = json.loads((ROOT / PACKAGE).read_text(encoding='utf-8'))
    lock = json.loads((ROOT / LOCK).read_text(encoding='utf-8'))
    remove = candidates(manifest, lock)
    if not remove:
        print('No redundant validator pins. Keeping the current dependency tree.')
        return
    overrides = manifest['overrides']
    for selector in remove:
        del overrides['renovate'][selector]
        del manifest['dependencies'][selector.split('@')[0]]
    if not overrides['renovate']:
        del overrides['renovate']
    if not overrides:
        del manifest['overrides']
    (ROOT / PACKAGE).write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8', newline='\n')
    sp.run(['npm', 'install', '--package-lock-only', '--ignore-scripts', '--no-audit', '--no-fund'],
           cwd=(ROOT / PACKAGE).parent, check=True, timeout=180)
    check_lock(lock, json.loads((ROOT / LOCK).read_text(encoding='utf-8')), manifest)
    print('Candidate validator cleanup:', ', '.join(remove))
    return digest()


def api(path, body=None, *, read_actions=False):
    args = ['gh', 'api', path]
    if body is not None:
        args.extend(['--method', 'POST', '--input', '-'])
    env = {**os.environ, 'GH_TOKEN': os.environ['GH_READ_TOKEN']} if read_actions else None
    result = sp.run(args, input=json.dumps(body) if body is not None else None, capture_output=True, env=env,
                    text=True, encoding='utf-8', check=True, timeout=60)
    return json.loads(result.stdout)


def publish(expected):
    env = os.environ
    if (env.get('GITHUB_ACTIONS') != 'true' or env.get('GITHUB_REF') != 'refs/heads/main'
            or env.get('GITHUB_EVENT_NAME') not in ('schedule', 'workflow_dispatch')
            or not env.get('GH_TOKEN') or not re.fullmatch(r'[0-9a-f]{64}', expected)
            or digest() != expected):
        raise ValueError('Only a verified main workflow candidate can be published')
    repository, base = env['GITHUB_REPOSITORY'], env['GITHUB_SHA']
    prefix = f'repos/{repository}'
    owner = repository.split('/')[0]
    changed = sp.check_output(['git', 'diff', '--name-only', base], cwd=ROOT, text=True).splitlines()
    if sorted(changed) != sorted([PACKAGE, LOCK]):
        raise ValueError('Expected only the validator manifest and lockfile')
    if api(f'{prefix}/git/ref/heads/main')['object']['sha'] != base:
        print('Main advanced. Waiting for a new assessment.')
        return
    for event, path in [('push', '.github/workflows/validate.yml'), ('dynamic', 'dynamic/github-code-scanning/codeql')]:
        runs = api(f'{prefix}/actions/runs?event={event}&branch=main&head_sha={base}&per_page=100',
                   read_actions=True)['workflow_runs']
        latest = next((run for run in runs if run['path'] == path and run['head_sha'] == base), None)
        if not latest or latest['conclusion'] != 'success':
            print(f'Waiting for {path} to pass on current main.')
            return
    pulls = api(f'{prefix}/pulls?state=all&head={owner}:{BRANCH}&base=main&per_page=1')
    marker = f'<!-- validator-cleanup:{expected} -->'
    if pulls and (pulls[0]['state'] == 'open' or marker in (pulls[0]['body'] or '')):
        print('A cleanup PR is already open or this candidate was reviewed.')
        return
    ref = 'refs/heads/' + BRANCH
    refs = api(f'{prefix}/git/matching-refs/heads/{BRANCH}')
    existing = next((row['object']['sha'] for row in refs if row['ref'] == ref), None)
    files = [{'path': path, 'mode': '100644', 'type': 'blob',
              'content': (ROOT / path).read_text(encoding='utf-8')} for path in (PACKAGE, LOCK)]
    parent = api(f'{prefix}/git/commits/{base}')
    tree = api(f'{prefix}/git/trees', {'base_tree': parent['tree']['sha'], 'tree': files})
    if existing:
        commit = api(f'{prefix}/git/commits/{existing}')
        if commit['tree']['sha'] != tree['sha'] or [p['sha'] for p in commit['parents']] != [base]:
            raise ValueError('Existing cleanup branch differs. Refusing to overwrite it.')
    else:
        commit = api(f'{prefix}/git/commits', {'message': TITLE, 'parents': [base], 'tree': tree['sha']})
        api(f'{prefix}/git/refs', {'ref': ref, 'sha': commit['sha']})
    if (api(f'{prefix}/git/ref/heads/main')['object']['sha'] != base
            or api(f'{prefix}/git/ref/heads/{BRANCH}')['object']['sha'] != commit['sha']):
        raise ValueError('Branches changed during cleanup. Refusing to open a PR.')
    run = f'https://github.com/{repository}/actions/runs/{env["GITHUB_RUN_ID"]}'
    body = (f'{marker}\nRemove redundant validator pins and regenerate the npm lockfile.\n\n'
            f'✅ [Security watch and candidate checks]({run}) passed for `{base[:12]}`.\n\n'
            'Review both files and wait for PR checks before merging. No relay runtime changes.')
    pull = api(f'{prefix}/pulls', {'title': TITLE, 'head': BRANCH, 'base': 'main', 'body': body})
    print(pull['html_url'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--publish')
    args = parser.parse_args()
    if args.publish is not None:
        publish(args.publish)
    else:
        fingerprint = prepare()
        if fingerprint and os.environ.get('GITHUB_OUTPUT'):
            with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
                output.write('candidate=' + fingerprint + '\n')
