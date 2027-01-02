#!/usr/bin/env python3
"""Preview evidence-backed rebuild retention; apply only a reviewed exact plan."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess as sp
import time

from registry_tools import ARCHES, VARIANTS, Client, architecture_digests, is_ghcr
from fleet_reports import FleetGuard, MAX_REPORT_AGE
from retention_cache import HubCache, QuotaDeferred, RESERVE, remaining_pulls, output, report as planning_message
import registry_recovery

spec = importlib.util.spec_from_file_location('retired_images', Path(__file__).with_name('prune-old-images.py'))
prune = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prune)
DIGEST = re.compile(r'sha256:[0-9a-f]{64}')


def backlog_limit():
    operation = os.environ.get('RETENTION_OPERATION', '')
    if operation not in ('backlog-plan', 'backlog-apply'):
        return None
    limit = os.environ.get('RETENTION_BACKLOG_GRAPHS', '')
    if (os.environ.get('GITHUB_EVENT_NAME') != 'workflow_dispatch'
            or os.environ.get('GITHUB_REF') != 'refs/heads/main'
            or not re.fullmatch('[0-9a-f]{40}', os.environ.get('GITHUB_SHA', ''))
            or not re.fullmatch('[1-5]', limit)):
        raise ValueError('Backlog cleanup requires a manual main dispatch with one to five graphs per registry')
    if operation == 'backlog-apply' and (os.environ.get('GITHUB_RUN_ATTEMPT') != '1'
            or not re.fullmatch('[0-9a-f]{64}', os.environ.get('RETENTION_PLAN_SHA256', ''))):
        raise ValueError('Start a new backlog-apply dispatch with the reviewed backlog-plan SHA256')
    return int(limit)


def measure_checks(client, reports):
    samples = []
    for report in reports:
        packages = prune.Packages(report['registry']) if is_ghcr(report['registry']) else None
        start = time.monotonic()
        verify(client, report, packages)
        split = time.monotonic()
        verify_layers(client, report)
        samples.append((split - start, time.monotonic() - split))
    return samples


def quota_block(hub_report, remaining, recovery_copies):
    reads = len(hub_report['manifest_targets']) + recovery_copies * hub_report['recovery_manifests']
    if remaining is None or remaining <= RESERVE + reads:
        return 'Insufficient confirmed Docker Hub quota before backlog intent'
    return None


def budget_block(reports, samples, elapsed, remaining, recovery_copies=0):
    estimate = 0
    for report, (snapshot, layers) in zip(reports, samples, strict=True):
        count = len(report['manifest_targets']) + len(report['package_targets'])
        estimate += (2 + 2 * count) * snapshot + 2 * layers + 30 * count
    total = elapsed + estimate * 1.25 + 600
    print(f'Backlog budget: {total / 60:.1f}/300 minutes including reserves, Hub pulls remaining {remaining}')
    if elapsed < 0 or total >= 300 * 60:
        return 'Insufficient job time before intent'
    return quota_block(reports[0], remaining, recovery_copies)


def check_backlog_budget(client, hub, reports, samples):
    started = int(os.environ.get('RETENTION_STARTED_AT', '0'))
    remaining = remaining_pulls(client, hub)
    reason = budget_block(reports, samples, time.time() - started, remaining)
    if reason:
        raise ValueError(reason + '. Review a fresh backlog preview.')


def check_in_parallel(check, items):
    with ThreadPoolExecutor(max_workers=6) as pool:
        for _ in pool.map(check, items):
            pass


class RetentionClient(Client):
    """Reuse immutable manifest bytes only after a fresh registry digest check."""

    def __init__(self, cwd=None, host=None):
        super().__init__(cwd, host)
        self.bodies = {}
        self.configs = {}
        self.cache = None

    def verified_config(self, registry, digest):
        if not DIGEST.fullmatch(digest):
            raise ValueError('Invalid protected config digest')
        key = (registry, digest)
        if key in self.configs:
            headers = self.run('blob', 'head', registry, digest, '--format', 'raw-headers')
            found = re.findall(r'(?im)^docker-content-digest:[ \t]*(\S+)', headers)
            if found:
                if found != [digest]:
                    raise ValueError('Protected config HEAD digest changed')
                return self.configs[key]
        raw = sp.check_output([self.executable, *self.options, 'blob', 'get', registry, digest],
                              cwd=self.cwd, stderr=sp.PIPE)
        if 'sha256:' + hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError('Protected config bytes changed')
        self.configs[key] = json.loads(raw)
        return self.configs[key]

    def manifest(self, reference):
        registry, separator, digest = reference.rpartition('@')
        if not separator or not DIGEST.fullmatch(digest):
            raise ValueError('Retention requires a full manifest digest')
        cache = self.cache if self.cache and registry == self.cache.repository else None
        raw = self.bodies.get(digest)
        disk_hit = raw is None and cache is not None and digest in cache.entries
        if disk_hit:
            raw = cache.entries[digest]
        if raw is not None:
            try:
                live = self.run('manifest', 'head', reference)
            except sp.CalledProcessError as error:
                if 'http 404' not in str(error.stderr):
                    raise
            else:
                if live != digest:
                    raise ValueError('Registry returned a different manifest digest')
                if disk_hit:
                    cache.hits += 1
                    self.bodies[digest] = raw
                return json.loads(raw)

        if cache:
            cache.before_get(self)
        try:
            raw = sp.check_output([self.executable, *self.options, 'manifest', 'get',
                                   reference, '--format', 'raw-body'], cwd=self.cwd, stderr=sp.PIPE)
        except sp.CalledProcessError as error:
            error.stderr = (error.stderr or b'').decode(errors='replace')
            raise
        if 'sha256:' + hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError('Registry manifest bytes do not match the requested digest')
        manifest = json.loads(raw)
        if cache:
            cache.remember(digest, raw)
        self.bodies[digest] = raw
        return manifest


def plan_hub(client, hub, catalog, policy, now, legacy, path, choices=None):
    if path is None:
        return plan_registry(client, hub, catalog, policy, now, None, legacy, choices)
    cache = HubCache(path, hub)
    client.cache = cache
    try:
        cache.probe(client)
        result = plan_registry(client, hub, catalog, policy, now, None, legacy, choices)
        cache.probe(client)
        return result
    except sp.CalledProcessError as error:
        if 'http 429' in str(error.stderr).lower():
            raise QuotaDeferred('Docker Hub returned HTTP 429 during planning.') from None
        raise
    finally:
        client.cache = None
        cache.finish()


def stamp(value):
    date = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if date.tzinfo is None:
        raise ValueError('Retention timestamps must include a timezone')
    return date.astimezone(timezone.utc)


def hash_json(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def validate_policy(policy, now, apply=False):
    limit = policy.get('max_graphs_per_registry', 1)
    if type(limit) is not int or not 1 <= limit <= 5:
        raise ValueError('Select one to five image graphs per registry')
    if (type(policy.get('keep_builds')) is not int or policy['keep_builds'] < 2
            or type(policy.get('grace_days')) is not int or policy['grace_days'] < 7
            or type(policy.get('deployment_review_complete')) is not bool):
        raise ValueError('Retain at least two builds and a seven-day grace period')
    for field in ('protected_digests', 'protected_image_ids'):
        if not isinstance(policy.get(field), list) or any(not isinstance(x, str) or not DIGEST.fullmatch(x) for x in policy[field]):
            raise ValueError('Protection lists must contain complete SHA256 digests')
    if apply:
        reviewed = policy.get('deployment_reviewed_at')
        if not policy['deployment_review_complete'] or not reviewed:
            raise ValueError('Deletion blocked: deployment coverage has not been verified')
        age = now - stamp(reviewed)
        if 'fleet_revision' in policy and not timedelta(0) <= age <= MAX_REPORT_AGE:
            raise ValueError('Deletion blocked: every signed report must be within the last 12 hours')
        if age < timedelta(0) or age > timedelta(days=7):
            raise ValueError('Deletion blocked: deployment review must be within the last seven days')


def deployment_protection(policy, now):
    result = {'reviewed_at': policy.get('deployment_reviewed_at'), 'ready': True,
              'reason': 'Complete deployment protection was reviewed within seven days'}
    try:
        validate_policy(policy, now, apply=True)
        if 'fleet_revision' in policy:
            result['reason'] = 'All enrolled engines supplied verified signed reports within the last 12 hours'
    except ValueError as error:
        result.update(ready=False, reason=str(error))
    return result


def missing(error):
    return 'http 404' in str(error.stderr) and 'MANIFEST_UNKNOWN' in str(error.stderr)


def visit_optional(graph, digest):
    if not DIGEST.fullmatch(digest):
        raise ValueError('Invalid publication digest')
    if digest in graph.manifests:
        return True
    try:
        graph.visit(digest)
    except sp.CalledProcessError as error:
        if digest in graph.manifests or not missing(error):
            raise
        return False
    return True


def evidence_row(graph, row, source=None):
    if (row.get('variant') not in VARIANTS or set(row.get('architectures', {})) != set(ARCHES)
            or set(row.get('image_ids', {})) != set(ARCHES)):
        raise ValueError('Publication evidence must identify both architectures and image configs')
    root = row['index_digest']
    present = visit_optional(graph, root)
    if present and architecture_digests(graph.manifests[root]) != row['architectures']:
        raise ValueError('Recorded architecture manifests differ from the registry')
    roots = {root} if present else set()
    versions = set()
    for arch, digest in row['architectures'].items():
        if not visit_optional(graph, digest):
            if present:
                raise ValueError('A published index references a missing architecture')
            continue
        roots.add(digest)
        manifest = graph.manifests[digest]
        if manifest.get('config', {}).get('digest') != row['image_ids'][arch]:
            raise ValueError('Recorded image config differs from the registry')
        config = graph.configs[row['image_ids'][arch]]
        labels = config.get('config', {}).get('Labels', {})
        if source is not None and labels.get('org.opencontainers.image.revision') != source:
            raise ValueError('Recorded source revision differs from the registry')
        version = labels.get('org.opencontainers.image.version', '')
        if config.get('architecture') != arch or not re.fullmatch(r'\d+\.\d+\.\d+' + ('-edge' if row['variant'] == 'edge' else ''), version):
            raise ValueError('Invalid recorded variant or architecture identity')
        versions.add(version.removesuffix('-edge'))
    if len(versions) > 1:
        raise ValueError('Architecture release versions disagree')
    if versions:
        version, = versions
        if row['tags'] != prune.tidy.public_tags(graph.registry, version, row['variant']):
            raise ValueError('Recorded publication tag conventions do not match')
    return roots


def legacy_roots(graph, legacy, keep):
    if legacy is None or graph.registry != legacy.get('registry'):
        return set()
    rows = legacy.get('builds')
    if not isinstance(rows, list):
        raise ValueError('Expected an exact reviewed legacy build list')
    roots, indexes = set(), set()
    for row in rows:
        version = row.get('version', '')
        index = row.get('index_digest', '')
        arches, approved = row.get('architectures', {}), row.get('manifest_digests', [])
        if (not re.fullmatch(r'\d+\.\d+\.\d+(?:-edge)?', version)
                or tuple(map(int, version.removesuffix('-edge').split('.'))) >= tuple(map(int, keep.split('.')))
                or not DIGEST.fullmatch(index) or index in indexes
                or set(arches) != set(ARCHES) or not isinstance(approved, list)
                or len(approved) != len(set(approved))
                or any(not DIGEST.fullmatch(x) for x in approved)
                or not {index, *arches.values()} <= set(approved)):
            raise ValueError('Invalid or newer legacy retirement identity')
        indexes.add(index)
        if visit_optional(graph, index):
            actual = {entry.get('platform', {}).get('architecture'): entry['digest']
                      for entry in graph.manifests[index].get('manifests', [])
                      if entry.get('platform', {}).get('architecture') in ARCHES}
            if (actual != arches or graph.closure([index]) != set(approved)
                    or graph.versions(index) != {version}):
                raise ValueError('Legacy graph differs from the reviewed complete architecture build')
        for digest in approved:
            if not visit_optional(graph, digest):
                continue
            if not graph.closure([digest]) <= set(approved) or not graph.versions(digest) <= {version}:
                raise ValueError('Legacy image differs from its reviewed retirement scope')
            roots.add(digest)
        for arch, digest in arches.items():
            if digest in graph.manifests:
                config = graph.configs.get(graph.manifests[digest].get('config', {}).get('digest'), {})
                if config.get('architecture') != arch:
                    raise ValueError('Legacy architecture identity differs')
    return roots


def plan_registry(client, registry, catalog, policy, now, packages=None, legacy=None, choices=None):
    validate_policy(policy, now)
    graph = prune.Graph(client, registry)
    tags = sorted(client.run('tag', 'ls', registry).splitlines())
    tag_roots = {tag: client.run('image', 'digest', registry + ':' + tag) for tag in tags}
    for digest in tag_roots.values():
        graph.visit(digest)
    current = [row for row in catalog['current'] if row['registry'] == registry]
    if len(current) != 2 or {row['variant'] for row in current} != set(VARIANTS):
        raise ValueError('Current publication must contain both variants in each registry')
    version, = {row['tags'][0] for row in current if row['variant'] == 'stable'}
    prune.verify_publication({'registry': registry, 'keep_version': version,
                              'protected': {'roots': tag_roots, 'manifests': graph.manifests}}, current)
    originals = catalog.get('original_image_ids', [])
    if len(originals) != 4 or len(set(originals)) != 4 or any(not DIGEST.fullmatch(x) for x in originals):
        raise ValueError('Missing original-release protection evidence')
    builds = {variant: {} for variant in VARIANTS}
    known, retained = set(), set(tag_roots.values())
    known.update(legacy_roots(graph, legacy, version))
    for publication in catalog['publications']:
        when = stamp(publication['published_at'])
        if when > now:
            raise ValueError('Publication timestamp is in the future')
        rows = [row for row in publication['rows'] if row['registry'] == registry]
        if len(rows) != 2 or {row['variant'] for row in rows} != set(VARIANTS):
            raise ValueError('Historical publication is incomplete')
        for row in rows:
            roots = evidence_row(graph, row, publication.get('source'))
            known.update(roots)
            entry = builds[row['variant']].setdefault(row['index_digest'], {'when': when, 'roots': roots})
            entry['when'] = max(entry['when'], when)
            entry['roots'].update(roots)
    for variant in VARIANTS:
        ordered = sorted(builds[variant].values(), key=lambda value: value['when'], reverse=True)
        for index, build in enumerate(ordered):
            if index < policy['keep_builds'] or now - build['when'] < timedelta(days=policy['grace_days']):
                retained.update(build['roots'])
    for digest in policy['protected_digests']:
        graph.visit(digest)
        retained.add(digest)
    entries = [] if packages is None else packages.versions()
    by_digest, identities = {}, set()
    for item in entries:
        identity = prune.package_identity(item)
        if (type(identity['id']) is not int or identity['id'] <= 0 or identity['id'] in identities
                or identity['digest'] in by_digest):
            raise ValueError('Invalid or duplicate package identity')
        identities.add(identity['id'])
        by_digest[identity['digest']] = identity
        graph.visit(identity['digest'])
        if any(tag_roots.get(tag) != identity['digest'] for tag in identity['tags']):
            raise ValueError('Package inventory disagrees with registry tags')
    if packages and any(root not in by_digest for root in tag_roots.values()):
        raise ValueError('Incomplete package inventory')
    candidate_graph = graph.closure(known)
    retained.update(digest for digest in by_digest if digest not in candidate_graph)
    engine_ids = set(policy['protected_image_ids'])
    unresolved = engine_ids - set(graph.manifests) - set(graph.configs)
    if unresolved:
        raise ValueError('Deployed image identities cannot be resolved in the registry graph')
    protected_configs = set(originals) | (engine_ids & set(graph.configs))
    protected_manifests = engine_ids | set(policy['protected_digests']) | (set(originals) & set(graph.manifests))
    for digest in graph.manifests:
        closure = graph.closure([digest])
        if closure & protected_manifests or any(
                graph.manifests[child].get('config', {}).get('digest') in protected_configs
                for child in closure):
            retained.add(digest)
    protected = graph.closure(retained)
    eligible = candidate_graph - protected
    children = {child for digest in eligible for child in graph.children(graph.manifests[digest])}
    roots = sorted(eligible - children)
    if graph.closure(roots) - protected != eligible:
        raise ValueError('Cannot partition the candidate manifest graph safely')
    limit = policy.get('max_graphs_per_registry', 1)
    report = {
        'registry': registry, 'keep_version': version, 'tag_inventory': tag_roots,
        'eligible_count': len(eligible),
        'protected': {'roots': tag_roots, 'manifests': {x: graph.manifests[x] for x in sorted(protected)}},
        'protected_configs': {manifest['config']['digest']: graph.configs[manifest['config']['digest']]
                              for x, manifest in graph.manifests.items() if x in protected and manifest.get('config')},
        'package_inventory': sorted(by_digest.values(), key=lambda item: item['id']),
        'unknown_hub_images': ('Not enumerated; only recorded publication digests can be targeted'
                               if packages is None else None),
    }
    for size in range(limit, 0, -1):
        batch = select_batch(graph, eligible, protected, roots, size, packages, by_digest)
        if len(batch['manifest_targets']) + len(batch['package_targets']) > size * 5:
            if size == limit:
                raise ValueError('Unexpectedly large image graph in the selected batch')
            continue
        batch.update(attempts=[], removed_manifests=[], removed_packages=[], applied=False)
        if choices is None:
            return {**report, **batch}
        batch['recovery_manifests'] = sum(len(graph.closure([root])) for root in batch['batch_roots'])
        choices[size] = {**report, **batch}
    return choices[limit]


def select_batch(graph, eligible, protected, roots, limit, packages, by_digest):
    selected = roots[:limit]
    deferred = graph.closure(roots[limit:]) - protected
    targets = eligible - deferred
    if packages is not None and not targets <= set(by_digest):
        raise ValueError('Missing package versions in the selected batch')
    ordered = sorted(targets, key=lambda digest: (-len(graph.closure([digest])), digest))
    package_targets = [by_digest[digest] for digest in ordered if digest in by_digest]
    if any(item['tags'] for item in package_targets):
        raise ValueError('Rebuild retention must never delete a tagged package version')
    return {'batch_roots': selected, 'deferred_count': len(deferred),
            'manifest_targets': ordered if packages is None else [], 'package_targets': package_targets}


def verify_tags(client, report):
    actual = sorted(client.run('tag', 'ls', report['registry']).splitlines())
    if actual != sorted(report['tag_inventory']):
        raise ValueError('Registry tag inventory changed after preview')


def verify(client, report, packages=None):
    verify_tags(client, report)
    prune.verify(client, report, heads_only=True)
    registry = report['registry']

    def check_manifest(item):
        digest, expected = item
        if client.manifest(registry + '@' + digest) != expected:
            raise ValueError('Protected image manifest changed: ' + digest)

    def check_config(item):
        digest, expected = item
        if hasattr(client, 'verified_config'):
            actual = client.verified_config(registry, digest)
        else:
            actual = json.loads(client.run('blob', 'get', registry, digest))
        if actual != expected:
            raise ValueError('Protected image config changed')

    check_in_parallel(check_manifest, report['protected']['manifests'].items())
    check_in_parallel(check_config, report['protected_configs'].items())
    if packages is not None:
        removed = {item['id'] for item in report['removed_packages']}
        expected = [item for item in report['package_inventory'] if item['id'] not in removed]
        actual = sorted((prune.package_identity(item) for item in packages.versions()), key=lambda item: item['id'])
        if actual != expected:
            raise ValueError('Package inventory changed after preview')


def apply_registry(client, report, packages=None, save=lambda: None, checkpoint=None):
    verify(client, report, packages)
    verify_layers(client, report)
    targets = report['package_targets'] if packages is not None else report['manifest_targets']
    for item in targets:
        digest = item['digest'] if packages is not None else item
        if digest in report['protected']['manifests']:
            raise ValueError('Deletion target overlaps a retained image')
        verify(client, report, packages)
        attempt = {'digest': digest, 'package_id': item['id'] if packages is not None else None, 'status': 'requested'}
        report['attempts'].append(attempt)
        save()
        if checkpoint:
            checkpoint(report['registry'], attempt)
        verify_tags(client, report)
        prune.verify(client, report, heads_only=True)
        if packages is not None:
            if prune.package_identity(packages.get(item['id'])) != item or item['tags']:
                raise ValueError('Package deletion target changed')
            packages.delete(item['id'])
        else:
            client.run('manifest', 'delete', report['registry'] + '@' + digest)
        try:
            client.manifest(report['registry'] + '@' + digest)
        except sp.CalledProcessError as error:
            if not missing(error):
                raise
        else:
            raise ValueError('Deletion not yet confirmed. Reconcile before another request.')
        if packages is not None:
            report['removed_packages'].append(item)
        else:
            report['removed_manifests'].append(digest)
        verify(client, report, packages)
        attempt['status'] = 'completed'
        save()
        if checkpoint:
            checkpoint(report['registry'], attempt)
    verify(client, report, packages)
    verify_layers(client, report)
    report['applied'] = True
    save()


def verify_layers(client, report):
    layers = {layer['digest'] for manifest in report['protected']['manifests'].values()
              for layer in manifest.get('layers', [])}

    def check_layer(digest):
        if not DIGEST.fullmatch(digest):
            raise ValueError('Invalid retained layer digest')
        client.run('blob', 'head', report['registry'], digest)

    check_in_parallel(check_layer, sorted(layers))


def choose_backlog(client, hub, candidates, fingerprint, planning_seconds, applying):
    if os.environ['RETENTION_OPERATION'] == 'backlog-apply':
        for reports in candidates:
            if fingerprint(reports) == os.environ['RETENTION_PLAN_SHA256']:
                if not applying:
                    reason = quota_block(reports[0], remaining_pulls(client, hub), recovery_copies=1)
                    if reason:
                        raise QuotaDeferred(reason)
                return reports
        raise ValueError('Deletion blocked: provide the SHA256 of an unchanged reviewed preview')

    largest = candidates[0]
    if not any(report['batch_roots'] for report in largest):
        return largest
    samples = measure_checks(client, largest)
    remaining = remaining_pulls(client, hub)
    # Apply plans twice, verifies once before intent and uploads a recovery copy.
    elapsed = 2 * planning_seconds + sum(sum(pair) for pair in samples) + 900
    for reports in candidates:
        reason = budget_block(reports, samples, elapsed, remaining, recovery_copies=2)
        if not reason:
            return reports
    raise QuotaDeferred(reason + ' even for the smallest available batch.')


def confirm_plan(expected, supplied):
    if not re.fullmatch(r'[0-9a-f]{64}', supplied) or supplied != expected:
        raise ValueError('Deletion blocked: provide the SHA256 of an unchanged reviewed preview')


def load_automation():
    auto_spec = importlib.util.spec_from_file_location('automatic_retention', Path(__file__).with_name('automatic-retention.py'))
    automatic = importlib.util.module_from_spec(auto_spec)
    auto_spec.loader.exec_module(automatic)
    return automatic


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--owner', required=True)
    parser.add_argument('--catalog', type=Path, required=True)
    parser.add_argument('--policy', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--fleet', action='store_true', help='Require a fresh signed inventory for each engine')
    parser.add_argument('--recovery-dir', type=Path, help='Downloaded OCI recovery batch required before deletion')
    parser.add_argument('--confirm-plan', default='')
    parser.add_argument('--legacy', type=Path, help='Exact reviewed legacy Hub graph identities')
    parser.add_argument('--automatic', action='store_true', help='Apply only after the live notice, interval and deployment gates')
    parser.add_argument('--ghcr-inventory', type=Path, help='Fresh workflow inventory for local preview only')
    parser.add_argument('--manifest-cache', type=Path, help='Verified Docker Hub manifest cache file')
    parser.add_argument('--defer-on-quota', action='store_true', help='Report a deferred preview without emitting a plan')
    args = parser.parse_args()
    limit = backlog_limit()
    if limit and (not args.fleet or not args.legacy or args.ghcr_inventory or not args.manifest_cache
                  or (args.apply and (not args.automatic or os.environ['RETENTION_OPERATION'] != 'backlog-apply'))):
        raise ValueError('Backlog cleanup requires the guarded workflow and live fleet, quota and registry checks')
    if args.defer_on_quota and (args.apply or not args.manifest_cache or args.output.exists()):
        raise ValueError('Quota deferral requires a cached preview with a fresh output path')
    if not re.fullmatch(r'[a-zA-Z0-9-]+', args.owner):
        raise ValueError('Invalid registry owner')
    now = datetime.now(timezone.utc)
    policy = json.loads(args.policy.read_text(encoding='utf-8'))
    catalog = json.loads(args.catalog.read_text(encoding='utf-8'))
    if args.apply and not args.fleet:
        raise ValueError('Deletion requires live signed fleet coverage')
    if args.fleet:
        fleet = FleetGuard(policy, args.owner.lower())
        policy = fleet.snapshot(now)
        print('Verified all enrolled engine reports.')
    validate_policy(policy, now, args.apply)
    planning_policy = dict(policy, max_graphs_per_registry=limit, backlog_source=os.environ['GITHUB_SHA']) if limit else policy
    if args.apply and policy.get('deletion_paused') is not False:
        raise ValueError('Registry deletion is paused. Only read-only previews are available.')
    legacy = json.loads(args.legacy.read_text(encoding='utf-8')) if args.legacy else None
    automatic = None
    gate = None
    if args.automatic or args.apply:
        if not args.apply or legacy is None or args.ghcr_inventory:
            raise ValueError('Automatic policy apply requires a live exact legacy scope and --apply')
        automatic = load_automation()

        def authorize():
            automatic.check_revision(args.owner + '/tor-guard-relay')
            decision = automatic.evaluate(args.owner + '/tor-guard-relay', policy, legacy,
                                          os.environ.get('REGISTRY_RETIREMENT_NOTICE_URL', ''),
                                          datetime.now(timezone.utc), int(os.environ.get('GITHUB_RUN_ID', '0')))
            if not decision['due']:
                raise ValueError('Deletion blocked: ' + decision['reason'])
            return decision

        gate = authorize()

    class SavedPackages:
        def versions(self):
            items = json.loads(args.ghcr_inventory.read_text(encoding='utf-8'))
            if not isinstance(items, list):
                raise ValueError('Expected a flat package inventory')
            return items

    client = RetentionClient()
    repository = args.owner + '/tor-guard-relay'
    before = prune.release_snapshot(repository)
    hub = args.owner.lower() + '/onion-relay'
    ghcr = 'ghcr.io/' + hub
    packages = SavedPackages() if args.ghcr_inventory else prune.Packages(ghcr)
    started = time.monotonic()
    hub_choices, github_choices = ({}, {}) if limit else (None, None)

    def plan_hash(rows):
        return hash_json({'policy': planning_policy, 'legacy': legacy, 'publication_run': catalog['publication_run'],
                          'releases_before': before, 'registries': rows})

    github_plan = plan_registry(client, ghcr, catalog, planning_policy, now, packages, legacy, github_choices)
    try:
        hub_plan = plan_hub(client, hub, catalog, planning_policy, now, legacy, args.manifest_cache, hub_choices)
        reports = [hub_plan, github_plan]
        if limit:
            sizes = sorted(hub_choices.keys() & github_choices.keys(), reverse=True)
            candidates = [[hub_choices[size], github_choices[size]] for size in sizes]
            reports = choose_backlog(client, hub, candidates, plan_hash, time.monotonic() - started, args.apply)
    except QuotaDeferred as error:
        if not args.defer_on_quota:
            raise SystemExit(str(error) + ' No deletion started.') from None
        output('plan_ready', 'false')
        print('::warning title=Retention deferred::' + str(error))
        planning_message(f'### ⏳ Retention deferred\n\n{error} No plan, recovery or deletion. '
                         'Start a fresh preview when time and quota allow. All protections will be rechecked.')
        return
    fingerprint = plan_hash(reports)
    protection = deployment_protection(policy, now)
    paused = policy.get('deletion_paused') is not False
    result = {'plan_sha256': fingerprint, 'deployment_review_complete': protection['ready'],
              'deployment_protection': protection, 'deletion_paused': paused,
              'releases_before': before, 'registries': reports, 'completed': False, 'automatic_gate': gate}
    if limit:
        result.update(backlog_graphs=limit, backlog_source=planning_policy['backlog_source'])

    def save():
        temp = args.output.with_suffix('.partial')
        temp.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8', newline='\n')
        temp.replace(args.output)

    save()
    if not args.apply:
        output('sha256', fingerprint)
        output('plan_ready', 'true')
    print(f'Preview SHA256: {fingerprint}', flush=True)
    for report in reports:
        print(f"{report['registry']}: {report['eligible_count']} potential targets, "
              f"{report['deferred_count']} deferred", flush=True)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with Path(os.environ['GITHUB_STEP_SUMMARY']).open('a', encoding='utf-8') as summary:
            summary.write(f"## 🛡️ Rebuild retention preview\n\nPlan SHA256: `{fingerprint}`\n\n")
            if limit:
                if os.environ['RETENTION_OPERATION'] == 'backlog-plan':
                    summary.write(f"New preview · review the receipt and use the same ceiling of {limit} for apply.\n\n")
                else:
                    summary.write(f"Current batch · ceiling of {limit} graphs per registry. Do not reuse this hash.\n\n")
            summary.write(f"Deployment coverage verified: **{protection['ready']}** · Deletion paused: **{paused}**\n\n")
            summary.write(protection['reason'] + '\n\n')
            for report in reports:
                count = len(report['manifest_targets']) + len(report['package_targets'])
                summary.write(f"- {report['registry']}: {report['eligible_count']} potential targets, "
                              f"{len(report['batch_roots'])} graphs, {count} in this batch, {report['deferred_count']} deferred\n")
            summary.write('\n📎 Review the protection graphs and limitations in the retained artifact before any removal.\n')
    if args.apply:
        confirm_plan(fingerprint, args.confirm_plan)
        if limit:
            confirm_plan(fingerprint, os.environ['RETENTION_PLAN_SHA256'])
        samples = measure_checks(client, reports)
        deployment = None
        if automatic and any(report['manifest_targets'] or report['package_targets'] for report in reports):
            if not args.recovery_dir:
                raise ValueError('Missing independent recovery batch')
            registry_recovery.recover(result, args.recovery_dir, args.owner.lower(), offline=True)
            if limit:
                check_backlog_budget(client, hub, reports, samples)
            fleet.recheck(policy, datetime.now(timezone.utc))
            if authorize() != gate:
                raise ValueError('Retirement authorization changed during planning')
            deployment = automatic.start(repository, fingerprint, gate['contract_sha256'])
            result['cleanup_deployment_id'] = deployment
            save()

        def checkpoint(registry, attempt):
            if not deployment:
                raise ValueError('Cannot delete without a durable retention record')
            if attempt['status'] == 'requested':
                moment = datetime.now(timezone.utc)
                validate_policy(policy, moment, apply=True)
                automatic.check_revision(repository)
                current = automatic.check_notice(repository, os.environ.get('REGISTRY_RETIREMENT_NOTICE_URL', ''),
                                                  policy, legacy, moment)
                if not current['due'] or current['notice_updated_at'] != gate['notice_updated_at']:
                    raise ValueError('Retirement notice changed during cleanup')
                fleet.recheck(policy, moment)
            automatic.checkpoint(repository, deployment, registry, attempt)

        try:
            for report in reports:
                packages = prune.Packages(report['registry']) if is_ghcr(report['registry']) else None
                apply_registry(client, report, packages, save, checkpoint)
            result['releases_after'] = prune.release_snapshot(repository)
            if result['releases_after'] != before:
                raise ValueError('GitHub release records or assets changed during cleanup')
            result['completed'] = True
            save()
            if deployment:
                automatic.finish(repository, deployment, 'success')
            outcome = 'completed' if deployment else 'clean'
            print('Retention ' + outcome)
            if limit and deployment and any(row['deferred_count'] for row in reports):
                output('next_preview', 'true')
            if os.environ.get('GITHUB_STEP_SUMMARY'):
                with Path(os.environ['GITHUB_STEP_SUMMARY']).open('a', encoding='utf-8') as summary:
                    summary.write(f'\n## 🧹 Retirement · {outcome.upper()}\n')
                    for report in reports:
                        count = len(report['removed_packages']) + len(report['removed_manifests'])
                        summary.write(f"- {report['registry']}: {count} verified removals, "
                                      f"{report['deferred_count']} deferred at planning time\n")
        except Exception:
            result['completed'] = False
            result['interrupted'] = True
            save()
            if deployment:
                automatic.finish(repository, deployment, 'failure')
            raise


if __name__ == '__main__':
    try:
        main()
    except sp.CalledProcessError as error:
        raise SystemExit(error.stderr or str(error)) from error
