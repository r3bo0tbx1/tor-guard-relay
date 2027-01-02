#!/usr/bin/env python3
"""Authorize automatic retention from a public notice and completed run history."""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess as sp

from fleet_reports import FleetGuard

spec = importlib.util.spec_from_file_location('rebuild_retention', Path(__file__).with_name('prune-rebuilds.py'))
rebuild = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rebuild)
ENVIRONMENT = 'registry-retention'


def api(path):
    return json.loads(sp.check_output(['gh', 'api', path], text=True, encoding='utf-8'))


def contract(policy, legacy):
    automatic = policy['automatic']
    return {'keep_builds': policy['keep_builds'], 'grace_days': policy['grace_days'],
            'migration_days': automatic['migration_days'], 'interval_days': automatic['interval_days'],
            'legacy_sha256': rebuild.hash_json(legacy), 'architectures': ['amd64', 'arm64'],
            'scope': 'Reviewed legacy digests and evidence-backed superseded rebuilds; preserve deployed, original and tagged images'}


def marker(policy, legacy):
    return 'registry-retirement-policy-sha256: ' + rebuild.hash_json(contract(policy, legacy))


def validate_settings(policy):
    automatic = policy.get('automatic', {})
    if (type(automatic.get('enabled')) is not bool
            or type(automatic.get('migration_days')) is not int or automatic['migration_days'] < 14
            or type(automatic.get('interval_days')) is not int or automatic['interval_days'] < 14
            or policy.get('grace_days', 0) < 14
            or not isinstance(automatic.get('acknowledged_failed_deployments'), list)
            or any(type(x) is not int or x <= 0 for x in automatic['acknowledged_failed_deployments'])):
        raise ValueError('Automatic retention requires a 14-day window, interval and image grace period')
    rebuild.validate_policy(policy, datetime.now(timezone.utc))


def prior_migration(repository, issue, policy, fingerprint, created, edited, fetch):
    proof = policy['automatic'].get('backlog_migration')
    if not proof:
        return None
    body = issue['body'].replace('\r\n', '\n').strip()
    if (issue.get('id') != proof['issue_id'] or fingerprint != proof['contract_sha256']
            or hashlib.sha256(body.encode()).hexdigest() != proof['notice_sha256']):
        return None
    identity = proof['deployment_id']
    if type(identity) is not int or identity <= 0:
        raise ValueError('Invalid migration evidence deployment')
    path = f'repos/{repository}/deployments/{identity}'
    record = fetch(path)
    payload = record.get('payload') or {}
    if (record.get('id') != identity or record.get('task') != 'registry-retention'
            or record.get('environment') != ENVIRONMENT or record.get('creator', {}).get('login') != 'github-actions[bot]'
            or payload.get('schema') != 1 or payload.get('contract_sha256') != fingerprint
            or payload.get('run_id') != proof['run_id']):
        return None
    statuses = fetch(path + '/statuses?per_page=100')
    if (not statuses or statuses[0]['state'] != 'success'
            or statuses[0].get('log_url') != f"https://github.com/{repository}/actions/runs/{proof['run_id']}"):
        return None
    start = rebuild.stamp(record['created_at'])
    finish = rebuild.stamp(statuses[0]['created_at'])
    if created + timedelta(days=policy['automatic']['migration_days']) <= start <= finish < edited:
        return identity
    return None


def check_notice(repository, url, policy, legacy, now, fetch=api):
    match = re.fullmatch(r'https://github\.com/' + re.escape(repository) + r'/issues/([1-9][0-9]*)', url or '')
    if not match:
        return {'due': False, 'reason': 'Publish the notice and set REGISTRY_RETIREMENT_NOTICE_URL to its issue URL'}
    metadata = fetch('repos/' + repository)
    if metadata.get('private') is not False:
        raise ValueError('The retirement notice must be publicly readable')
    issue = fetch(f'repos/{repository}/issues/{match[1]}')
    if (issue.get('html_url') != url or 'pull_request' in issue or issue.get('state') != 'open'
            or issue.get('author_association') not in {'OWNER', 'MEMBER', 'COLLABORATOR'}
            or issue.get('user', {}).get('type') != 'User'
            or marker(policy, legacy) not in (issue.get('body') or '').splitlines()):
        return {'due': False, 'reason': 'Notice is closed, untrusted or does not match the reviewed retention contract'}
    backlog = rebuild.backlog_limit()
    if backlog:
        published = issue['body'].replace('\r\n', '\n').strip()
        reviewed = (Path(__file__).resolve().parents[2] / 'docs/REGISTRY-RETIREMENT-NOTICE.md').read_text(encoding='utf-8')
        if published != reviewed.strip() or '**Additional cleanup**' not in published:
            return {'due': False, 'reason': 'Backlog cleanup requires the exact reviewed additional cleanup notice'}
    created, edited = rebuild.stamp(issue['created_at']), rebuild.stamp(issue['updated_at'])
    if edited < created or created > now or edited > now:
        raise ValueError('Invalid retirement notice publication timestamps')
    deadline = edited + timedelta(days=policy['automatic']['migration_days'])
    fingerprint = rebuild.hash_json(contract(policy, legacy))
    result = {'notice_url': url, 'notice_updated_at': edited.isoformat(), 'contract_sha256': fingerprint}
    if backlog and now < deadline:
        evidence = prior_migration(repository, issue, policy, fingerprint, created, edited, fetch)
        if evidence:
            result['prior_migration_deployment'] = evidence
            deadline = edited
    return {**result, 'due': now >= deadline, 'not_before': deadline.isoformat(),
            'reason': 'Notice window complete' if now >= deadline else 'Waiting for the full notice window'}


def history(repository, current_run, acknowledged, fetch=api):
    """Durable deployment records survive artifact expiry and lost runners."""
    latest = latest_interruption = None
    page = 1
    while True:
        records = fetch(f'repos/{repository}/deployments?environment={ENVIRONMENT}&task=registry-retention&per_page=100&page={page}')
        for record in records:
            payload = record.get('payload', {})
            if (not isinstance(payload, dict) or payload.get('schema') != 1
                    or type(payload.get('run_id')) is not int
                    or not re.fullmatch(r'[0-9a-f]{64}', payload.get('plan_sha256', ''))):
                raise ValueError('Invalid automatic cleanup deployment record')
            # Reruns keep GITHUB_RUN_ID. Never ignore this run's previous intent;
            # a retry after a killed runner must be reconciled like any other.
            statuses = fetch(f'repos/{repository}/deployments/{record["id"]}/statuses?per_page=100')
            complete = bool(statuses) and statuses[0]['state'] == 'success'
            if not complete and record['id'] not in acknowledged:
                return latest, latest_interruption, f'Reconcile interrupted cleanup deployment {record["id"]} (run {payload["run_id"]}) before acknowledging it in the policy'
            # Count an acknowledged attempt too: reconciliation is not permission
            # to retry immediately. Failed requests can complete asynchronously.
            finished = rebuild.stamp(statuses[0]['created_at'] if statuses else record['created_at'])
            latest = max(latest, finished) if latest else finished
            if not complete:
                latest_interruption = max(latest_interruption, finished) if latest_interruption else finished
        if len(records) < 100:
            break
        page += 1
    return latest, latest_interruption, None


def evaluate(repository, policy, legacy, url, now, current_run=0, fetch=api):
    result = eligibility(repository, policy, legacy, url, now, current_run, fetch)
    if result['reason'].startswith('Reconcile interrupted'):
        state = 'interrupted'
    elif policy.get('deletion_paused') is not False:
        state = 'paused'
        result['due'] = False
        result['reason'] = 'Registry deletion paused by policy or activation setting. ' + result['reason']
    elif result['due']:
        state = 'ready'
    elif result['reason'].startswith('Waiting for'):
        state = 'waiting'
    else:
        state = 'blocked'
    return {**result, 'state': state}


def eligibility(repository, policy, legacy, url, now, current_run=0, fetch=api):
    validate_settings(policy)
    protection = rebuild.deployment_protection(policy, now)
    if not policy['automatic']['enabled']:
        return {'due': False, 'reason': 'Automatic retention is disabled', 'deployment_protection': protection}
    result = check_notice(repository, url, policy, legacy, now, fetch)
    result['deployment_protection'] = protection
    if not result['due']:
        return result
    last, interruption, blocked = history(repository, current_run, policy['automatic']['acknowledged_failed_deployments'], fetch)
    if blocked:
        return {**result, 'due': False, 'reason': blocked}
    if last and last > now:
        raise ValueError('Automatic cleanup history is in the future')
    limit = rebuild.backlog_limit()
    if limit:
        result['backlog_graphs'] = limit
    wait_from = interruption if limit else last
    if wait_from:
        next_run = wait_from + timedelta(days=policy['automatic']['interval_days'])
        result['next_cleanup_at'] = next_run.isoformat()
        if now < next_run:
            return {**result, 'due': False, 'reason': 'Waiting for the 14-day cleanup interval'}
    if not protection['ready']:
        return {**result, 'due': False, 'reason': protection['reason']}
    if limit:
        return {**result, 'reason': 'A reviewed backlog batch is eligible subject to exact plan and recovery checks'}
    return {**result, 'reason': 'Notice, interval and deployment protection permit a fresh cleanup plan'}


def check_revision(repository):
    revision = os.environ.get('GITHUB_SHA', '')
    if (os.environ.get('GITHUB_REF') != 'refs/heads/main'
            or os.environ.get('GITHUB_REPOSITORY') != repository
            or not re.fullmatch('[0-9a-f]{40}', revision)
            or sp.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip() != revision
            or api(f'repos/{repository}/git/ref/heads/main')['object']['sha'] != revision):
        raise ValueError('Registry retirement requires the current main revision')


def post(path, body):
    return json.loads(sp.check_output(['gh', 'api', '--method', 'POST', path, '--input', '-'],
                                     input=json.dumps(body), text=True, encoding='utf-8'))


def start(repository, plan_sha256, contract_sha256):
    run = int(os.environ['GITHUB_RUN_ID'])
    revision = sp.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
    if run <= 0 or not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise ValueError('Automatic apply requires a trusted workflow revision and run')
    payload = {'schema': 1, 'run_id': run, 'plan_sha256': plan_sha256, 'contract_sha256': contract_sha256}
    if limit := rebuild.backlog_limit():
        payload.update(operation='backlog-apply', backlog_graphs=limit)
    record = post(f'repos/{repository}/deployments', {
        'ref': revision, 'task': 'registry-retention', 'environment': ENVIRONMENT,
        'auto_merge': False, 'required_contexts': [], 'production_environment': False,
        'transient_environment': False, 'description': 'Guarded automatic registry retention',
        'payload': payload})
    identity = record['id']
    if type(identity) is not int or identity <= 0:
        raise ValueError('No durable automatic cleanup identity was created')
    finish(repository, identity, 'in_progress')
    return identity


def finish(repository, identity, state):
    post(f'repos/{repository}/deployments/{identity}/statuses', {
        'state': state, 'auto_inactive': False,
        'log_url': f'https://github.com/{repository}/actions/runs/' + os.environ['GITHUB_RUN_ID'],
        'description': 'Registry retention ' + state})


def checkpoint(repository, identity, registry, attempt):
    target = str(attempt['package_id'] or attempt['digest'])
    post(f'repos/{repository}/deployments/{identity}/statuses', {
        'state': 'in_progress', 'auto_inactive': False,
        'log_url': f'https://github.com/{repository}/actions/runs/' + os.environ['GITHUB_RUN_ID'],
        'description': f"{attempt['status']} {registry}@{target}"})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repository', required=True)
    parser.add_argument('--policy', type=Path, required=True)
    parser.add_argument('--legacy', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--notice-draft', type=Path)
    parser.add_argument('--fleet', action='store_true', help='Check the live signed GitHub roster')
    args = parser.parse_args()
    if not re.fullmatch(r'[a-zA-Z0-9-]+/tor-guard-relay', args.repository):
        raise ValueError('Expected the relay repository')
    policy = json.loads(args.policy.read_text(encoding='utf-8'))
    legacy = json.loads(args.legacy.read_text(encoding='utf-8'))
    if args.notice_draft:
        validate_settings(policy)
        timing = policy['automatic']
        proof = timing.get('backlog_migration')
        amendment = ''
        if proof and proof['contract_sha256'] == rebuild.hash_json(contract(policy, legacy)):
            amendment = ('**Timing change for existing images.** The previous notice promised a new wait after every edit. '
                         'We are shortening that wait for the scope first announced in October 2026. '
                         'Once the revised workflow is in place, maintainers may resume reviewed backlog cleanup immediately, '
                         'including before January 15, 2027. The [first successful cleanup](https://github.com/'
                         f"{args.repository}/actions/runs/{proof['run_id']}) covered the same retention rules and legacy list. "
                         'If you rely on an older digest, migrate or request protection now.\n\n')
        text = ('# 🧹 Container image retention notice\n\n' + amendment +
                'We retire older container images from Docker Hub and GHCR. '
                f'New or expanded retirement scopes require {timing["migration_days"]} full days of public notice.\n\n'
                f'**Scheduled cleanups** are at least {timing["interval_days"]} days apart and wait '
                f'{timing["migration_days"]} days after a notice edit.\n\n'
                '**Additional cleanup** may take place between scheduled runs whenever maintainers deem it necessary, '
                'for example to clear a backlog or manage storage. Each additional batch requires a reviewed deletion plan '
                'and the same image age, deployment protection and recovery checks. The workflow may enforce a longer wait.\n\n'
                'We protect current stable and edge images, their AMD64 and ARM64 components, original releases '
                'and reviewed deployment and rollback digests. '
                f'We keep at least {policy["keep_builds"]} recent builds per variant. '
                f'Superseded builds must be at least {policy["grace_days"]} days old before removal.\n\n'
                'The exact initial legacy digest list is in '
                '[build/retired-image-builds.json](https://github.com/' + args.repository +
                '/blob/main/build/retired-image-builds.json). '
                'Only those reviewed digests and superseded builds covered by the rolling retention policy are eligible.\n\n'
                'Operators pinned to older digests should migrate or request protection before the window ends. '
                'Fresh pulls of retired digests will fail, including on ARM64. Running containers alone '
                'do not guarantee a future pull. Verify encrypted recovery backups and relay fingerprints when upgrading.\n\n'
                'Before each batch, we verify fresh fleet reports, publication and security evidence, '
                'live registry data and an offline restore of the selected images. Interrupted cleanup requires reconciliation. '
                'GitHub releases, source tags and uploaded release assets remain available.\n\n' + marker(policy, legacy) + '\n')
        args.notice_draft.write_text(text, encoding='utf-8', newline='\n')
        return
    if args.fleet:
        policy = FleetGuard(policy, args.repository.split('/')[0].lower()).snapshot(datetime.now(timezone.utc))
        print('Verified all enrolled engine reports.')
    result = evaluate(args.repository, policy, legacy, os.environ.get('REGISTRY_RETIREMENT_NOTICE_URL', ''),
                      datetime.now(timezone.utc), int(os.environ.get('GITHUB_RUN_ID', '0')))
    args.output.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8', newline='\n')
    state = result['state']
    print(f"Retention {state}: {result['reason']}")
    if state in ('blocked', 'interrupted', 'paused'):
        print('::warning title=Registry retention ' + state + '::' + result['reason'])
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as stream:
            stream.write('due=' + str(result['due']).lower() + '\n')
            stream.write('state=' + state + '\n')
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as stream:
            stream.write('## 🧹 Registry retention · ' + state.upper() + '\n\n' + result['reason'] + '\n\n')
            if args.fleet:
                stream.write('Verified all enrolled engine reports.\n\n')
            if not result['due']:
                stream.write('**No deletion authorized.** See [the retention guide](https://github.com/'
                             + args.repository + '/blob/main/docs/REGISTRY-RETENTION.md).\n\n')
            if result.get('not_before'):
                stream.write('Notice deadline (UTC): `' + result['not_before'] + '`\n')
            if result.get('prior_migration_deployment'):
                stream.write(f"\nPrior migration verified against deployment `{result['prior_migration_deployment']}`.\n")
            protection = result['deployment_protection']
            stream.write('\nDeployment protection: ' + protection['reason'] + '\n')
            if protection['reviewed_at']:
                stream.write('Fleet reviewed (UTC): `' + protection['reviewed_at'] + '`\n')


if __name__ == '__main__':
    main()
