"""Exercise the automatic deletion clock, durable history and exact legacy scope."""
import copy
from contextlib import contextmanager
from datetime import timedelta
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import tempfile
import unittest
from unittest import mock
from urllib.parse import urlsplit

from test_rebuild_retention import Builds, NOW, POLICY, load, rebuild
from test_registry_retention import digest

auto = load('automatic_retention_tests', 'scripts/release/automatic-retention.py')
REPOSITORY = 'fixture/tor-guard-relay'
URL = 'https://github.com/' + REPOSITORY + '/issues/1'
LEGACY = {'registry': 'fixture/onion-relay', 'builds': []}
BACKLOG = {'GITHUB_EVENT_NAME': 'workflow_dispatch', 'GITHUB_REF': 'refs/heads/main',
           'GITHUB_SHA': 'a' * 40, 'GITHUB_RUN_ATTEMPT': '1', 'RETENTION_OPERATION': 'backlog-apply',
           'RETENTION_BACKLOG_GRAPHS': '2', 'RETENTION_PLAN_SHA256': 'f' * 64}


@contextmanager
def retention_clock():
    """Keep CLI time aligned with the catalog, notice and review fixtures."""
    with mock.patch.object(rebuild, 'datetime', wraps=rebuild.datetime) as clock:
        clock.now.return_value = NOW
        yield


def policy():
    value = copy.deepcopy(POLICY)
    value.update(grace_days=14, deployment_review_complete=True, deployment_reviewed_at=NOW.isoformat())
    value['automatic'] = {'enabled': True, 'migration_days': 14, 'interval_days': 14,
                          'acknowledged_failed_deployments': []}
    return value


class NoticeAPI:
    def __init__(self, settings, age=14):
        self.issue = {'html_url': URL, 'state': 'open', 'author_association': 'OWNER',
                      'user': {'type': 'User'}, 'body': auto.marker(settings, LEGACY),
                      'created_at': (NOW - timedelta(days=age)).isoformat(),
                      'updated_at': (NOW - timedelta(days=age)).isoformat()}
        self.records, self.statuses, self.private = [], {}, False
        self.calls = []

    def __call__(self, path):
        self.calls.append(path)
        if path == 'repos/' + REPOSITORY:
            return {'private': self.private}
        if '/issues/' in path:
            return self.issue
        if '/statuses?' in path:
            return self.statuses[int(path.split('/deployments/')[1].split('/')[0])]
        if '/deployments?' in path:
            return self.records
        raise AssertionError(path)

    def record(self, identity, state='success', days=14, run_id=42):
        self.records.append({'id': identity, 'created_at': (NOW - timedelta(days=days)).isoformat(),
                             'payload': {'schema': 1, 'run_id': run_id, 'plan_sha256': '1' * 64}})
        self.statuses[identity] = [{'state': state, 'created_at': (NOW - timedelta(days=days)).isoformat()}]


class WorkflowTests(unittest.TestCase):
    def test_generated_notice_matches_checked_in_policy_and_timing(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            draft = Path(tmp) / 'notice.md'
            args = ['retention', '--repository', 'r3bo0tbx1/tor-guard-relay',
                    '--policy', str(root / 'build/registry-retention.json'),
                    '--legacy', str(root / 'build/retired-image-builds.json'),
                    '--output', str(Path(tmp) / 'gate.json'), '--notice-draft', str(draft)]
            with mock.patch.object(sys, 'argv', args):
                auto.main()
            self.assertEqual(draft.read_text(encoding='utf-8'),
                             (root / 'docs/REGISTRY-RETIREMENT-NOTICE.md').read_text(encoding='utf-8'))

    def test_quota_deferrals_cannot_reach_recovery_apply_or_evidence_archive(self):
        workflow = (Path(__file__).resolve().parents[1] / '.github/workflows/cleanup.yml').read_text(encoding='utf-8')
        apply, rest = workflow.split('\n  automatic-apply:', 1)[1].split('\n  rebuild-retention:', 1)
        preview, archive = rest.split('\n  archive-evidence:', 1)
        self.assertIn("needs.rebuild-retention.outputs.plan_ready == 'true'", archive)
        for job in (apply, preview):
            self.assertIn('--defer-on-quota', job)
            self.assertLess(job.index('restore_manifests'), job.index('id: preview'))
            self.assertLess(job.index('id: preview'), job.index('save_manifests'))
            for step in job.split('\n      - ')[1:]:
                if 'registry_recovery.py' in step or '--apply' in step or 'id: backup' in step:
                    self.assertIn("steps.preview.outputs.plan_ready == 'true'", step)
        self.assertEqual(apply.count('--manifest-cache "$RUNNER_TEMP/relay-manifests.json"'), 2)
        self.assertIn("steps.preview.outputs.cache_changed == 'true'", apply)

    def test_manual_preview_rehearses_before_uploading_only_the_receipt_and_metadata(self):
        workflow = (Path(__file__).resolve().parents[1] / '.github/workflows/cleanup.yml').read_text(encoding='utf-8')
        job = workflow.split('\n  rebuild-retention:', 1)[1].split('\n  archive-evidence:', 1)[0]
        self.assertNotIn('--apply', job)
        self.assertNotIn(': write', job)
        preview, upload = job.split('uses: actions/upload-artifact@', 1)
        self.assertLess(preview.index('prune-rebuilds.py'), preview.index('registry_recovery.py'))
        self.assertIn("inputs.operation == 'rebuild-plan' || inputs.operation == 'backlog-plan'", preview)
        self.assertIn('--preview rebuild-retention.json --directory "$RUNNER_TEMP/preview-oci"', preview)
        self.assertIn('recovery-rehearsal.json', upload)
        self.assertNotIn('preview-oci', upload)

    def test_only_successful_apply_can_offer_the_next_read_only_preview(self):
        workflow = (Path(__file__).resolve().parents[1] / '.github/workflows/cleanup.yml').read_text(encoding='utf-8')
        apply, preview = workflow.split('\n  rebuild-retention:', 1)
        preview, archive = preview.split('\n  archive-evidence:', 1)
        self.assertIn('next_preview: ${{ steps.apply.outputs.next_preview }}', apply)
        self.assertIn('needs: automatic-apply', preview)
        self.assertIn("needs.automatic-apply.result == 'success' && needs.automatic-apply.outputs.next_preview == 'true'", preview)
        self.assertIn("!cancelled() && github.ref == 'refs/heads/main'", preview)
        self.assertIn("!cancelled() && needs.rebuild-retention.result == 'success'", archive)
        self.assertIn("inputs.operation == 'backlog-apply') && steps.preview.outputs.plan_ready == 'true'", preview)
        self.assertEqual(preview.count('export RETENTION_OPERATION=backlog-plan'), 2)
        self.assertNotIn('--apply', preview)
        self.assertNotIn(': write', preview)

    def test_every_apply_requires_fleet_and_downloaded_recovery(self):
        workflow = (Path(__file__).resolve().parents[1] / '.github/workflows/cleanup.yml').read_text(encoding='utf-8')
        self.assertEqual(workflow.count('--apply'), 1)
        self.assertIn("inputs.operation == 'rebuild-apply' || inputs.operation == 'backlog-apply'", workflow)
        self.assertIn('RETENTION_OPERATION: ${{ inputs.operation }}', workflow)
        self.assertIn('RETENTION_PLAN_SHA256: ${{ inputs.plan_sha256 }}', workflow)
        self.assertIn('RETENTION_BACKLOG_GRAPHS: ${{ inputs.backlog_graphs }}', workflow)
        for line in workflow.splitlines():
            if 'prune-rebuilds.py' in line or 'automatic-retention.py' in line:
                self.assertIn('--fleet', line)
        job = workflow.split('\n  automatic-apply:', 1)[1].split('\n  rebuild-retention:', 1)[0]
        checks = ['needs.automatic-gate.outputs.due', 'group: registry-publishing', 'automatic-retention.py',
                  'check-retention-ready.py', 'collect-retention-builds.py', 'prune-rebuilds.py',
                  'inputs.plan_sha256', 'registry_recovery.py', 'id: backup',
                  'artifact-ids: ${{ steps.backup.outputs.artifact-id }}', 'cmp automatic-retention-preview.json',
                  '--recovery-dir "$RUNNER_TEMP/recovery-readback"', '--apply --automatic --confirm-plan']
        start = 0
        for check in checks:
            start = job.index(check, start) + len(check)


class AutomaticClockTests(unittest.TestCase):
    def setUp(self):
        self.policy = policy()
        self.api = NoticeAPI(self.policy)

    def evaluate(self, now=NOW, url=URL, run=100):
        return auto.evaluate(REPOSITORY, self.policy, LEGACY, url, now, run, self.api)

    def test_no_notice_blocks_without_mutation_or_history_calls(self):
        self.assertFalse(self.evaluate(url='')['due'])
        self.assertFalse(self.api.calls)

    def test_apply_rejects_stale_main_and_wrong_ref(self):
        sha = 'a' * 40
        with mock.patch.dict(os.environ, GITHUB_SHA=sha, GITHUB_REF='refs/heads/main',
                             GITHUB_REPOSITORY=REPOSITORY), mock.patch.object(auto.sp, 'check_output', return_value=sha), \
                mock.patch.object(auto, 'api', return_value={'object': {'sha': sha}}) as api:
            auto.check_revision(REPOSITORY)
            api.return_value = {'object': {'sha': 'b' * 40}}
            with self.assertRaisesRegex(ValueError, 'main revision'):
                auto.check_revision(REPOSITORY)
            api.reset_mock()
            os.environ['GITHUB_REF'] = 'refs/heads/other'
            with self.assertRaisesRegex(ValueError, 'main revision'):
                auto.check_revision(REPOSITORY)
            api.assert_not_called()

    def test_migration_pause_is_independent_of_the_notice_clock(self):
        self.assertEqual(self.evaluate()['state'], 'ready')
        self.policy['deletion_paused'] = True
        paused = self.evaluate()
        self.assertFalse(paused['due'])
        self.assertEqual(paused['state'], 'paused')
        self.assertEqual(paused['contract_sha256'], auto.rebuild.hash_json(auto.contract(self.policy, LEGACY)))
        del self.policy['deletion_paused']
        self.assertFalse(self.evaluate()['due'])
        self.api.record(1, state='in_progress')
        self.assertEqual(self.evaluate()['state'], 'interrupted')

    def test_waiting_and_blocked_are_distinct(self):
        self.assertEqual(self.evaluate(NOW - timedelta(seconds=1))['state'], 'waiting')
        self.policy['deployment_reviewed_at'] = (NOW - timedelta(days=8)).isoformat()
        self.assertEqual(self.evaluate()['state'], 'blocked')
        self.assertFalse(rebuild.deployment_protection(self.policy, NOW)['ready'])

    def test_exact_fourteen_days_and_one_second_before(self):
        self.assertFalse(self.evaluate(NOW - timedelta(seconds=1))['due'])
        self.assertTrue(self.evaluate()['due'])

    def test_notice_edit_restarts_full_window(self):
        self.api.issue['updated_at'] = (NOW - timedelta(days=13)).isoformat()
        self.assertFalse(self.evaluate()['due'])

    def test_foreign_url_pull_request_closed_bot_or_untrusted_author_cannot_authorize(self):
        self.assertFalse(self.evaluate(url=URL.replace('fixture', 'foreign'))['due'])
        for field, value in [('pull_request', {}), ('state', 'closed'), ('author_association', 'NONE'),
                             ('user', {'type': 'Bot'}), ('body', 'unrelated announcement')]:
            original = copy.deepcopy(self.api.issue)
            self.api.issue[field] = value
            if field == 'pull_request':
                self.api.issue[field] = {'url': 'pull'}
            self.assertFalse(self.evaluate()['due'])
            self.api.issue = original

    def test_private_notice_and_future_date_fail_closed(self):
        self.api.private = True
        with self.assertRaisesRegex(ValueError, 'publicly'):
            self.evaluate()
        self.api.private = False
        self.api.issue['updated_at'] = (NOW + timedelta(seconds=1)).isoformat()
        with self.assertRaisesRegex(ValueError, 'timestamps'):
            self.evaluate()

    def test_changed_scope_or_retention_contract_requires_matching_notice(self):
        self.policy['keep_builds'] = 3
        self.assertFalse(self.evaluate()['due'])
        self.assertNotEqual(auto.marker(policy(), LEGACY), auto.marker(policy(), {**LEGACY, 'builds': ['new']}))

    def test_protection_refresh_does_not_change_published_contract(self):
        original = auto.marker(self.policy, LEGACY)
        self.policy['protected_digests'] = [digest('additional-protection')]
        self.policy['deployment_reviewed_at'] = (NOW - timedelta(days=1)).isoformat()
        self.assertEqual(original, auto.marker(self.policy, LEGACY))
        self.assertTrue(self.evaluate()['due'])

    def test_disabled_short_interval_or_short_grace_cannot_enable_deletion(self):
        self.policy['automatic']['enabled'] = False
        self.assertFalse(self.evaluate()['due'])
        for field in ('migration_days', 'interval_days'):
            settings = policy()
            settings['automatic'][field] = 13
            with self.assertRaises(ValueError):
                auto.validate_settings(settings)
        settings = policy()
        settings['grace_days'] = 13
        with self.assertRaises(ValueError):
            auto.validate_settings(settings)

    def test_stale_or_incomplete_fleet_review_waits_without_deleting(self):
        self.policy['deployment_reviewed_at'] = (NOW - timedelta(days=8)).isoformat()
        result = self.evaluate()
        self.assertFalse(result['due'])
        self.assertIn('seven days', result['reason'])
        self.policy['deployment_review_complete'] = False
        self.assertFalse(self.evaluate()['due'])

    def test_notice_wait_also_reports_stale_or_incomplete_protection(self):
        self.api.issue['updated_at'] = (NOW - timedelta(days=1)).isoformat()
        for complete, reviewed in ((True, NOW - timedelta(days=8)), (False, NOW)):
            with self.subTest(complete=complete):
                self.policy.update(deployment_review_complete=complete,
                                   deployment_reviewed_at=reviewed.isoformat())
                result = self.evaluate()
                self.assertFalse(result['due'])
                self.assertIn('notice window', result['reason'])
                self.assertFalse(result['deployment_protection']['ready'])
                self.assertEqual(result['deployment_protection']['reviewed_at'], reviewed.isoformat())
                self.assertFalse(any('/deployments?' in path for path in self.api.calls))

    def test_valid_protection_does_not_shorten_notice_window(self):
        self.api.issue['updated_at'] = (NOW - timedelta(days=1)).isoformat()
        result = self.evaluate()
        self.assertTrue(result['deployment_protection']['ready'])
        self.assertFalse(result['due'])

    def test_successful_cleanup_interval_is_fourteen_full_days(self):
        self.api.record(1)
        self.assertFalse(self.evaluate(NOW - timedelta(seconds=1))['due'])
        self.assertTrue(self.evaluate()['due'])

    def test_failed_missing_status_and_in_progress_records_block_even_reruns(self):
        for state in ('failure', 'error', 'in_progress', 'pending', 'inactive'):
            self.api.records.clear()
            self.api.record(1, state, days=30, run_id=100)
            self.assertFalse(self.evaluate(run=100)['due'])
        self.api.statuses[1] = []
        self.assertFalse(self.evaluate()['due'])

    def test_reviewed_failed_attempt_still_observes_interval(self):
        self.api.record(1, 'failure', days=13)
        self.policy['automatic']['acknowledged_failed_deployments'] = [1]
        self.assertFalse(self.evaluate()['due'])
        self.api.statuses[1][0]['created_at'] = (NOW - timedelta(days=14)).isoformat()
        self.assertTrue(self.evaluate()['due'])

    def test_history_api_error_propagates_instead_of_authorizing(self):
        def broken(path):
            if '/deployments?' in path:
                raise RuntimeError('API unavailable')
            return self.api(path)
        with self.assertRaises(RuntimeError):
            auto.evaluate(REPOSITORY, self.policy, LEGACY, URL, NOW, fetch=broken)

    def test_inactive_status_never_automatically_hides_failed_attempts(self):
        with mock.patch.object(auto, 'post') as post, mock.patch.dict(os.environ, {'GITHUB_RUN_ID': '7'}):
            auto.finish(REPOSITORY, 9, 'success')
        self.assertFalse(post.call_args.args[1]['auto_inactive'])


@mock.patch.dict(os.environ, BACKLOG)
class BacklogGateTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        self.policy = policy()
        self.legacy = json.loads((root / 'build/retired-image-builds.json').read_text())
        self.api = NoticeAPI(self.policy)
        self.api.issue['body'] = (root / 'docs/REGISTRY-RETIREMENT-NOTICE.md').read_text(encoding='utf-8')
        self.api.record(1, days=1)

    def gate(self):
        return auto.evaluate(REPOSITORY, self.policy, self.legacy, URL, NOW, 123, self.api)

    def test_only_backlog_can_follow_a_recent_success(self):
        self.assertTrue(self.gate()['due'])
        for mode in ('', 'automatic-run', 'rebuild-apply'):
            with mock.patch.dict(os.environ, RETENTION_OPERATION=mode):
                self.assertEqual(self.gate()['state'], 'waiting')

    def test_no_dispatch_shortcuts(self):
        for name, value in [('GITHUB_RUN_ATTEMPT', '2'), ('GITHUB_EVENT_NAME', 'schedule'),
                            ('GITHUB_REF', 'refs/heads/fork'), ('GITHUB_SHA', ''),
                            ('RETENTION_PLAN_SHA256', ''), ('RETENTION_PLAN_SHA256', 'x' * 64),
                            ('RETENTION_BACKLOG_GRAPHS', '0'), ('RETENTION_BACKLOG_GRAPHS', '6')]:
            with self.subTest(name=name, value=value), mock.patch.dict(os.environ, {name: value}), \
                    self.assertRaises(ValueError):
                self.gate()

    def test_exact_notice_and_full_window_still_required(self):
        self.assertTrue(self.gate()['due'])
        self.api.issue['updated_at'] = (NOW - timedelta(days=14) + timedelta(seconds=1)).isoformat()
        self.assertEqual(self.gate()['state'], 'waiting')
        self.api.issue['updated_at'] = self.api.issue['created_at']
        self.api.issue['body'] = auto.marker(self.policy, self.legacy)
        self.assertEqual(self.gate()['state'], 'blocked')

    def test_interruption_cooldown_survives_a_later_success(self):
        self.api.record(2, 'failure', days=13)
        self.assertEqual(self.gate()['state'], 'interrupted')
        self.policy['automatic']['acknowledged_failed_deployments'] = [2]
        self.assertEqual(self.gate()['state'], 'waiting')
        self.api.statuses[2][0]['created_at'] = (NOW - timedelta(days=14)).isoformat()
        self.assertTrue(self.gate()['due'])

    def test_pause_and_stale_signed_reports_block_backlog(self):
        self.policy['deletion_paused'] = True
        self.assertEqual(self.gate()['state'], 'paused')
        self.policy.update(deletion_paused=False, fleet_revision='f' * 64,
                           deployment_reviewed_at=(NOW - timedelta(hours=13)).isoformat())
        self.assertEqual(self.gate()['state'], 'blocked')


@mock.patch.dict(os.environ, BACKLOG)
class PriorMigrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        self.policy = json.loads((root / 'build/registry-retention.json').read_text())
        self.policy.update(deployment_review_complete=True, deployment_reviewed_at=NOW.isoformat())
        self.legacy = json.loads((root / 'build/retired-image-builds.json').read_text())
        proof = self.policy['automatic']['backlog_migration']
        self.proof = proof
        self.api = NoticeAPI(self.policy, age=60)
        self.api.issue.update(id=proof['issue_id'], updated_at=NOW.isoformat(),
                              body=(root / 'docs/REGISTRY-RETIREMENT-NOTICE.md').read_text(encoding='utf-8'))
        self.api.record(proof['deployment_id'], days=1, run_id=proof['run_id'])
        self.record = self.api.records[0]
        self.record.update(task='registry-retention', environment=auto.ENVIRONMENT, creator={'login': 'github-actions[bot]'})
        self.record['payload']['contract_sha256'] = proof['contract_sha256']
        self.status = self.api.statuses[proof['deployment_id']][0]
        self.status['log_url'] = f"https://github.com/{REPOSITORY}/actions/runs/{proof['run_id']}"

    def gate(self):
        def fetch(path):
            if path == f"repos/{REPOSITORY}/deployments/{self.proof['deployment_id']}":
                return self.record
            return self.api(path)
        return auto.evaluate(REPOSITORY, self.policy, self.legacy, URL, NOW, 123, fetch)

    def test_prior_migration_only_allows_reviewed_backlog(self):
        for mode in ('backlog-plan', 'backlog-apply'):
            with mock.patch.dict(os.environ, RETENTION_OPERATION=mode):
                result = self.gate()
                self.assertTrue(result['due'])
                self.assertEqual(result['prior_migration_deployment'], self.record['id'])
        for mode in ('', 'automatic-run', 'rebuild-apply'):
            with mock.patch.dict(os.environ, RETENTION_OPERATION=mode):
                self.assertEqual(self.gate()['state'], 'waiting')

    def test_changed_or_unproven_scope_cannot_use_prior_wait(self):
        for obj, key, value in [(self.api.issue, 'id', 1), (self.proof, 'notice_sha256', '0' * 64),
                                (self.proof, 'contract_sha256', '0' * 64), (self.record, 'task', 'other'),
                                (self.record['payload'], 'run_id', 9), (self.record['payload'], 'contract_sha256', '0' * 64),
                                (self.status, 'state', 'failure'), (self.status, 'log_url', 'other'),
                                (self.status, 'created_at', NOW.isoformat()),
                                (self.api.issue, 'created_at', (NOW - timedelta(days=14)).isoformat())]:
            with self.subTest(key=key), mock.patch.dict(obj, {key: value}):
                self.assertFalse(self.gate()['due'])
        self.legacy['builds'].pop()
        self.assertEqual(self.gate()['state'], 'blocked')

    def test_prior_migration_preserves_interruption_fleet_and_pause_checks(self):
        self.api.record(2, 'failure', days=1)
        self.assertEqual(self.gate()['state'], 'interrupted')
        self.policy['automatic']['acknowledged_failed_deployments'] = [2]
        self.assertEqual(self.gate()['state'], 'waiting')
        self.api.records.pop()
        self.policy['deletion_paused'] = True
        self.assertEqual(self.gate()['state'], 'paused')
        self.policy.update(deletion_paused=False, fleet_revision='f' * 64,
                           deployment_reviewed_at=(NOW - timedelta(hours=13)).isoformat())
        self.assertEqual(self.gate()['state'], 'blocked')


class LegacyScopeTests(unittest.TestCase):
    def setUp(self):
        self.registry = 'fixture/onion-relay'
        self.fixture = Builds(self.registry)
        self.policy = policy()
        arches = {arch: self.fixture.image('legacy-' + arch, '2.1.0', arch) for arch in ('amd64', 'arm64')}
        self.root = digest('legacy-index')
        self.fixture.manifests[self.root] = {'manifests': [
            {'digest': value, 'platform': {'os': 'linux', 'architecture': arch}} for arch, value in arches.items()]}
        self.legacy = {'registry': self.registry, 'builds': [{'index_digest': self.root, 'version': '2.1.0',
                         'architectures': arches, 'manifest_digests': sorted([self.root, *arches.values()])}]}

    def plan(self):
        return rebuild.plan_registry(self.fixture, self.registry, self.fixture.catalog, self.policy, NOW, legacy=self.legacy)

    def test_exact_legacy_index_and_children_are_eligible_and_repeat_is_safe(self):
        report = self.plan()
        self.assertTrue(set(self.legacy['builds'][0]['manifest_digests']) <= set(report['manifest_targets']))
        rebuild.apply_registry(self.fixture, report)
        self.assertFalse(self.plan()['manifest_targets'])
        self.assertTrue(self.fixture.tags['latest'] in self.fixture.manifests)

    def test_new_tag_or_deployment_pin_protects_both_legacy_architectures(self):
        self.policy['protected_image_ids'] = [self.legacy['builds'][0]['architectures']['arm64']]
        report = self.plan()
        self.assertFalse(set(self.legacy['builds'][0]['manifest_digests']) & set(report['manifest_targets']))

    def test_changed_graph_or_newer_version_cannot_expand_allowlist(self):
        row = self.legacy['builds'][0]
        row['manifest_digests'].append(digest('unreviewed'))
        with self.assertRaisesRegex(ValueError, 'reviewed complete'):
            self.plan()
        row['version'] = '2.2.0'
        with self.assertRaisesRegex(ValueError, 'newer'):
            self.plan()
        self.assertFalse(self.fixture.deletions)

    def test_manual_apply_with_automatic_policy_cannot_bypass_missing_notice(self):
        with tempfile.TemporaryDirectory() as work:
            work = Path(work)
            for name, data in [('catalog', self.fixture.catalog), ('legacy', self.legacy)]:
                (work / (name + '.json')).write_text(json.dumps(data))
            arguments = ['retention', '--owner', 'fixture', '--policy', str(work / 'policy.json'),
                         '--catalog', str(work / 'catalog.json'), '--legacy', str(work / 'legacy.json'),
                         '--output', str(work / 'result.json'), '--apply', '--fleet']
            cases = [('fresh', timedelta(), 'Publish the notice'),
                     ('seven-day boundary', timedelta(days=7), 'Publish the notice'),
                     ('expired', timedelta(days=7, seconds=1), 'seven days'),
                     ('future', -timedelta(seconds=1), 'seven days')]
            for name, age, reason in cases:
                with self.subTest(review=name):
                    self.policy['deployment_reviewed_at'] = (NOW - age).isoformat()
                    (work / 'policy.json').write_text(json.dumps(self.policy))
                    with retention_clock(), mock.patch.object(sys, 'argv', arguments), \
                            mock.patch.object(rebuild, 'FleetGuard') as guard, \
                            mock.patch.object(rebuild, 'load_automation', return_value=auto), \
                            mock.patch.object(auto, 'check_revision'), \
                            mock.patch.object(rebuild, 'RetentionClient') as client:
                        guard.return_value.snapshot.return_value = self.policy
                        with mock.patch.dict(os.environ, {'REGISTRY_RETIREMENT_NOTICE_URL': ''}):
                            with self.assertRaisesRegex(ValueError, reason):
                                rebuild.main()
                        client.assert_not_called()
                    self.assertFalse((work / 'result.json').exists())


class AutomaticApplyTests(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.TemporaryDirectory()
        self.addCleanup(self.work.cleanup)
        self.directory = Path(self.work.name)
        self.fleet = mock.Mock()
        self.recovery = mock.Mock()
        self.hub, self.ghcr = Builds('fixture/onion-relay'), Builds('ghcr.io/fixture/onion-relay')
        catalog = copy.deepcopy(self.hub.catalog)
        catalog['current'] = catalog['current'] + self.ghcr.catalog['current']
        for item, other in zip(catalog['publications'], self.ghcr.catalog['publications']):
            item['rows'] += other['rows']
        settings = policy()
        for name, data in [('policy', settings), ('catalog', catalog), ('legacy', LEGACY)]:
            (self.directory / (name + '.json')).write_text(json.dumps(data))
        self.arguments = ['retention', '--owner', 'fixture', '--fleet', '--policy', str(self.directory / 'policy.json'),
                          '--catalog', str(self.directory / 'catalog.json'), '--legacy', str(self.directory / 'legacy.json'),
                          '--output', str(self.directory / 'result.json')]
        hub, ghcr = self.hub, self.ghcr
        class Router:
            def select(self, reference):
                parsed = urlsplit('https://' + reference)
                path = parsed.path.partition('@')[0].partition(':')[0]
                fixture = {('fixture', '/onion-relay'): hub,
                           ('ghcr.io', '/fixture/onion-relay'): ghcr}.get((parsed.netloc, path))
                if fixture is None or parsed.query or parsed.fragment:
                    raise ValueError('Unexpected fixture registry')
                return fixture
            def run(self, *args):
                return self.select(args[2]).run(*args)
            def manifest(self, reference):
                return self.select(reference).manifest(reference)
        self.router = Router()

    def test_router_accepts_only_exact_fixture_registry_and_repository(self):
        self.assertIs(self.router.select('fixture/onion-relay:latest'), self.hub)
        self.assertIs(self.router.select('ghcr.io/fixture/onion-relay@' + digest('image')), self.ghcr)
        for reference in ('ghcr.io.attacker/fixture/onion-relay', 'attacker/ghcr.io/fixture/onion-relay',
                          'ghcr.io@attacker/fixture/onion-relay', 'ghcr.io/other/onion-relay',
                          'ghcr.io/fixture/onion-relay?next=attacker', 'ghcr.io/fixture/onion-relay#fragment'):
            with self.subTest(reference=reference), self.assertRaisesRegex(ValueError, 'Unexpected fixture registry'):
                self.router.select(reference)

    def invoke(self, arguments, automatic=None):
        self.fleet.snapshot.return_value = json.loads((self.directory / 'policy.json').read_text())
        with retention_clock(), mock.patch.object(sys, 'argv', arguments), \
                mock.patch.object(rebuild, 'FleetGuard', return_value=self.fleet), \
                mock.patch.object(rebuild.registry_recovery, 'recover', self.recovery), \
                mock.patch.object(rebuild, 'RetentionClient', return_value=self.router), \
                mock.patch.object(rebuild.prune, 'Packages', return_value=self.ghcr), \
                mock.patch.object(rebuild.prune, 'release_snapshot', return_value=[]):
            if automatic:
                with mock.patch.object(rebuild, 'load_automation', return_value=automatic):
                    rebuild.main()
            else:
                rebuild.main()

    def prepare(self, preview_options=()):
        self.invoke([*self.arguments, *preview_options])
        fingerprint = json.loads((self.directory / 'result.json').read_text())['plan_sha256']
        automatic = mock.Mock()
        automatic.evaluate.return_value = {'due': True, 'contract_sha256': '2' * 64, 'notice_updated_at': 'original'}
        automatic.check_notice.return_value = {'due': True, 'notice_updated_at': 'original'}
        def start(*args):
            self.assertFalse(self.hub.deletions or self.ghcr.deletions)
            return 99
        automatic.start.side_effect = start
        return self.arguments + ['--apply', '--automatic', '--recovery-dir', str(self.directory / 'readback'),
                                 '--confirm-plan', fingerprint], automatic

    def test_quota_stops_preview_and_apply_before_intent(self):
        out = self.directory / 'outputs'
        cache = ['--manifest-cache', str(self.directory / 'manifests.json')]
        with mock.patch.dict(os.environ, GITHUB_OUTPUT=str(out), GITHUB_STEP_SUMMARY=''), \
                mock.patch.object(rebuild.HubCache, 'probe', side_effect=rebuild.QuotaDeferred('low quota')):
            self.invoke(self.arguments + cache + ['--defer-on-quota'])
            self.assertEqual(out.read_text(), 'plan_ready=false\n')
            self.assertFalse((self.directory / 'result.json').exists())
            args, automatic = self.prepare()
            with self.assertRaisesRegex(SystemExit, 'low quota'):
                self.invoke(args + cache, automatic)
            automatic.start.assert_not_called()
            self.assertFalse(self.hub.deletions or self.ghcr.deletions)

    def test_backlog_review_is_scoped_to_operation_source_and_size(self):
        args, automatic = self.prepare()
        cache = ['--manifest-cache', str(self.directory / 'manifests.json')]
        with mock.patch.dict(os.environ, BACKLOG), mock.patch.object(rebuild.HubCache, 'probe'), \
                mock.patch.object(rebuild, 'remaining_pulls', return_value=190):
            os.environ['RETENTION_OPERATION'] = 'backlog-plan'
            self.invoke(self.arguments + cache)
            plan = json.loads((self.directory / 'result.json').read_text())
            self.assertEqual([len(row['batch_roots']) for row in plan['registries']], [2, 2])
            self.assertNotEqual(plan['plan_sha256'], args[-1])
            args[-1] = plan['plan_sha256']
            with self.assertRaisesRegex(ValueError, 'guarded workflow'):
                self.invoke(args + cache, automatic)
            os.environ['RETENTION_OPERATION'] = 'backlog-apply'
            with self.assertRaisesRegex(ValueError, 'unchanged reviewed preview'):
                self.invoke(args + cache, automatic)
            os.environ['RETENTION_PLAN_SHA256'] = plan['plan_sha256']
            for field, value in [('GITHUB_SHA', 'b' * 40), ('RETENTION_BACKLOG_GRAPHS', '1')]:
                with mock.patch.dict(os.environ, {field: value}), self.assertRaisesRegex(ValueError, 'unchanged reviewed'):
                    self.invoke(args + cache, automatic)
            automatic.start.assert_not_called()
            self.assertFalse(self.hub.deletions or self.ghcr.deletions)

    def test_backlog_checks_budget_and_offline_restore_before_intent(self):
        cache = ['--manifest-cache', str(self.directory / 'manifests.json')]
        with mock.patch.dict(os.environ, BACKLOG), mock.patch.object(rebuild.HubCache, 'probe'), \
                mock.patch.object(rebuild, 'remaining_pulls', return_value=200) as quota, \
                mock.patch.object(rebuild.time, 'time', return_value=20000):
            os.environ['RETENTION_OPERATION'] = 'backlog-plan'
            args, automatic = self.prepare(cache)
            plan = json.loads((self.directory / 'result.json').read_text())
            os.environ.update(RETENTION_OPERATION='backlog-apply', RETENTION_PLAN_SHA256=plan['plan_sha256'],
                              RETENTION_STARTED_AT='2200')
            with self.assertRaisesRegex(ValueError, 'Insufficient job time'):
                self.invoke(args + cache, automatic)
            os.environ['RETENTION_STARTED_AT'] = '19000'
            for remaining in (None, 20):
                quota.return_value = remaining
                with self.assertRaisesRegex(ValueError, 'quota'):
                    self.invoke(args + cache, automatic)
            automatic.start.assert_not_called()
            self.assertFalse(self.hub.deletions or self.ghcr.deletions)
            quota.return_value = 200
            self.recovery.reset_mock()
            self.invoke(args + cache, automatic)
            self.assertTrue(self.recovery.call_args.kwargs['offline'])
            automatic.finish.assert_called_once_with(REPOSITORY, 99, 'success')
            for fixture, report in zip((self.hub, self.ghcr), plan['registries']):
                self.assertEqual(len(fixture.deletions), len(report['manifest_targets']) + len(report['package_targets']))
                self.assertTrue(set(report['protected']['manifests']) <= set(fixture.manifests))

    def test_adaptive_preview_picks_smaller_exact_plan_and_does_not_expand_on_apply(self):
        cache = ['--manifest-cache', str(self.directory / 'manifests.json')]
        outputs = self.directory / 'outputs'
        with mock.patch.dict(os.environ, BACKLOG, GITHUB_OUTPUT=str(outputs), GITHUB_STEP_SUMMARY=''), \
                mock.patch.object(rebuild.HubCache, 'probe'), \
                mock.patch.object(rebuild, 'remaining_pulls', return_value=30) as quota, \
                mock.patch.object(rebuild.time, 'time', return_value=20000):
            os.environ['RETENTION_OPERATION'] = 'backlog-plan'
            args, automatic = self.prepare(cache)
            plan = json.loads((self.directory / 'result.json').read_text())
            self.assertEqual(plan['backlog_graphs'], 2)
            self.assertEqual([len(row['batch_roots']) for row in plan['registries']], [1, 1])
            os.environ.update(RETENTION_OPERATION='backlog-apply', RETENTION_PLAN_SHA256=args[-1],
                              RETENTION_STARTED_AT='19000')
            quota.return_value = 26
            (self.directory / 'result.json').unlink()
            self.invoke(self.arguments + cache + ['--defer-on-quota'])
            self.assertFalse((self.directory / 'result.json').exists())
            quota.return_value = 190
            self.invoke(self.arguments + cache, automatic)
            self.assertEqual(json.loads((self.directory / 'result.json').read_text()), plan)
            self.invoke(args + cache, automatic)
            result = json.loads((self.directory / 'result.json').read_text())
            self.assertTrue(result['completed'])
            self.assertIn('next_preview=true', outputs.read_text())
            for original, applied in zip(plan['registries'], result['registries'], strict=True):
                self.assertEqual(original['manifest_targets'], applied['removed_manifests'])
                self.assertEqual(original['package_targets'], applied['removed_packages'])
                self.assertGreater(original['deferred_count'], 0)

    def test_adaptive_preview_accounts_for_layers_only_at_boundaries_and_defers_if_too_slow(self):
        cache = ['--manifest-cache', str(self.directory / 'manifests.json')]
        with mock.patch.dict(os.environ, BACKLOG), mock.patch.object(rebuild.HubCache, 'probe'), \
                mock.patch.object(rebuild, 'remaining_pulls', return_value=190) as quota, \
                mock.patch.object(rebuild, 'measure_checks', return_value=[(450, 100)] * 2) as checks:
            os.environ['RETENTION_OPERATION'] = 'backlog-plan'
            self.invoke(self.arguments + cache)
            result = self.directory / 'result.json'
            plan = json.loads(result.read_text())
            self.assertEqual([len(row['batch_roots']) for row in plan['registries']], [1, 1])
            checks.return_value = [(10, 500)] * 2
            self.invoke(self.arguments + cache)
            self.assertEqual([len(row['batch_roots']) for row in json.loads(result.read_text())['registries']], [2, 2])
            result.unlink()
            for sample, remaining in [(950, 190), (1, None), (1, 29)]:
                checks.return_value = [(sample, 5)] * 2
                quota.return_value = remaining
                self.invoke(self.arguments + cache + ['--defer-on-quota'])
                self.assertFalse(result.exists())
            self.assertFalse(self.hub.deletions or self.ghcr.deletions)

    def test_successive_reviewed_batches_drain_only_eligible_graphs(self):
        cache = ['--manifest-cache', str(self.directory / 'manifests.json')]
        outputs = self.directory / 'outputs'
        protected = [dict(fixture.tags) for fixture in (self.hub, self.ghcr)]
        seen = set()
        with mock.patch.dict(os.environ, BACKLOG, GITHUB_OUTPUT=str(outputs), GITHUB_STEP_SUMMARY=''), \
                mock.patch.object(rebuild.HubCache, 'probe'), \
                mock.patch.object(rebuild, 'remaining_pulls', return_value=30), \
                mock.patch.object(rebuild.time, 'time', return_value=20000):
            for step in range(5):
                os.environ.update(RETENTION_OPERATION='backlog-plan', RETENTION_BACKLOG_GRAPHS='5')
                args, automatic = self.prepare(cache)
                plan = json.loads((self.directory / 'result.json').read_text())
                self.assertNotIn(args[-1], seen)
                seen.add(args[-1])
                if step == 4:
                    self.assertTrue(all(row['eligible_count'] == 0 for row in plan['registries']))
                    break
                self.assertTrue(all(row['eligible_count'] == 12 - step * 3 for row in plan['registries']))
                os.environ.update(RETENTION_OPERATION='backlog-apply', RETENTION_PLAN_SHA256=args[-1],
                                  RETENTION_STARTED_AT='19000')
                outputs.write_text('')
                self.invoke(args + cache, automatic)
                automatic.finish.assert_called_once_with(REPOSITORY, 99, 'success')
                self.assertEqual('next_preview=true' in outputs.read_text(), step < 3)
                for index, fixture in enumerate((self.hub, self.ghcr)):
                    self.assertEqual(len(fixture.deletions), 3)
                    self.assertEqual(fixture.tags, protected[index])
                    self.assertTrue(set(plan['registries'][index]['protected']['manifests']) <= fixture.manifests.keys())
                    fixture.deletions.clear()

    def test_completed_batch_cannot_authorize_next_batch(self):
        cache = ['--manifest-cache', str(self.directory / 'manifests.json')]
        with mock.patch.dict(os.environ, BACKLOG), mock.patch.object(rebuild.HubCache, 'probe'), \
                mock.patch.object(rebuild, 'remaining_pulls', return_value=180), \
                mock.patch.object(rebuild.time, 'time', return_value=20000):
            os.environ.update(RETENTION_OPERATION='backlog-plan', RETENTION_BACKLOG_GRAPHS='1')
            args, automatic = self.prepare(cache)
            os.environ.update(RETENTION_OPERATION='backlog-apply', RETENTION_PLAN_SHA256=args[-1],
                              RETENTION_STARTED_AT='19000')
            self.invoke(args + cache, automatic)
            first = (list(self.hub.deletions), list(self.ghcr.deletions))
            self.assertTrue(all(first))
            with self.assertRaisesRegex(ValueError, 'unchanged reviewed preview'):
                self.invoke(args + cache, automatic)
            automatic.start.assert_called_once()
            self.assertEqual(first, (self.hub.deletions, self.ghcr.deletions))
            self.assertTrue(json.loads((self.directory / 'result.json').read_text())['completed'])
            os.environ['RETENTION_OPERATION'] = 'backlog-plan'
            self.invoke(self.arguments + cache)
            next_plan = json.loads((self.directory / 'result.json').read_text())
            self.assertNotEqual(next_plan['plan_sha256'], args[-1])
            self.assertTrue(all(r['batch_roots'] for r in next_plan['registries']))

    def test_429_after_intent_preserves_interrupted_status(self):
        args, automatic = self.prepare()
        call = self.hub.run

        def fail(*parts):
            if parts[:2] == ('manifest', 'delete'):
                raise sp.CalledProcessError(1, parts, stderr='[http 429]')
            return call(*parts)

        self.hub.run = fail
        with self.assertRaises(sp.CalledProcessError):
            self.invoke(args, automatic)
        automatic.finish.assert_called_once_with(REPOSITORY, 99, 'failure')
        result = json.loads((self.directory / 'result.json').read_text())
        self.assertTrue(result['interrupted'])
        self.assertEqual(result['registries'][0]['attempts'][0]['status'], 'requested')

    def test_static_approval_and_missing_recovery_cannot_authorize_removal(self):
        args, automatic = self.prepare()
        with self.assertRaisesRegex(ValueError, 'signed fleet'):
            self.invoke([arg for arg in args if arg != '--fleet'], automatic)
        with self.assertRaisesRegex(ValueError, 'recovery batch'):
            self.invoke(args[:args.index('--recovery-dir')] + args[-2:], automatic)
        self.recovery.side_effect = ValueError('Corrupt backup')
        with self.assertRaisesRegex(ValueError, 'Corrupt backup'):
            self.invoke(args, automatic)
        automatic.start.assert_not_called()
        self.assertFalse(self.hub.deletions or self.ghcr.deletions)

    def test_fleet_drift_blocks_before_and_during_batch(self):
        args, automatic = self.prepare()
        self.fleet.recheck.side_effect = ValueError('Fleet changed')
        with self.assertRaisesRegex(ValueError, 'Fleet changed'):
            self.invoke(args, automatic)
        automatic.start.assert_not_called()
        self.fleet.recheck.side_effect = [None, None, ValueError('Fleet changed')]
        with self.assertRaisesRegex(ValueError, 'Fleet changed'):
            self.invoke(args, automatic)
        self.assertEqual(len(self.hub.deletions), 1)
        self.assertFalse(self.ghcr.deletions)
        automatic.finish.assert_called_once_with(REPOSITORY, 99, 'failure')

    def test_main_or_notice_change_after_intent_stops_first_request(self):
        for item in ('main', 'notice'):
            with self.subTest(item=item):
                args, automatic = self.prepare()
                if item == 'main':
                    automatic.check_revision.side_effect = [None, None, ValueError('main changed')]
                else:
                    automatic.check_notice.return_value = {'due': False}
                with self.assertRaisesRegex(ValueError, 'changed'):
                    self.invoke(args, automatic)
                self.assertFalse(self.hub.deletions or self.ghcr.deletions)
                automatic.finish.assert_called_once_with(REPOSITORY, 99, 'failure')

    def test_durable_intent_precedes_deletion_and_success_follows_verification(self):
        arguments, automatic = self.prepare()
        self.invoke(arguments, automatic)
        automatic.start.assert_called_once()
        automatic.finish.assert_called_once_with(REPOSITORY, 99, 'success')
        result = json.loads((self.directory / 'result.json').read_text())
        self.assertTrue(result['completed'])
        self.assertEqual(result['cleanup_deployment_id'], 99)
        self.assertEqual(len(self.hub.deletions), 12)
        self.assertEqual(len(self.ghcr.deletions), 12)
        self.assertEqual(automatic.checkpoint.call_count, 48)
        self.assertEqual(self.fleet.recheck.call_count, 25)
        self.recovery.assert_called_once()
        self.assertTrue(self.recovery.call_args.kwargs['offline'])

    def test_pause_blocks_manual_and_automatic_apply_even_with_valid_review(self):
        path = self.directory / 'policy.json'
        settings = json.loads(path.read_text())
        settings['deletion_paused'] = True
        path.write_text(json.dumps(settings))
        args, automatic = self.prepare()
        for invocation in (args, [arg for arg in args if arg != '--automatic']):
            with self.assertRaisesRegex(ValueError, 'paused'):
                self.invoke(invocation, automatic)
        automatic.start.assert_not_called()
        self.assertFalse(self.hub.deletions or self.ghcr.deletions)

    def test_notice_change_during_planning_stops_before_intent(self):
        args, automatic = self.prepare()
        automatic.evaluate.side_effect = [automatic.evaluate.return_value, {'due': False, 'reason': 'Notice edited'}]
        with self.assertRaisesRegex(ValueError, 'Notice edited'):
            self.invoke(args, automatic)
        automatic.start.assert_not_called()
        self.assertFalse(self.hub.deletions or self.ghcr.deletions)

    def test_no_registry_request_after_failed_durable_checkpoint(self):
        args, automatic = self.prepare()
        automatic.checkpoint.side_effect = RuntimeError('Journal unavailable')
        with self.assertRaisesRegex(RuntimeError, 'Journal unavailable'):
            self.invoke(args, automatic)
        self.assertFalse(self.hub.deletions or self.ghcr.deletions)
        automatic.finish.assert_called_once_with(REPOSITORY, 99, 'failure')

    def test_empty_plan_does_not_create_cleanup_history(self):
        policy_path = self.directory / 'policy.json'
        settings = json.loads(policy_path.read_text())
        settings['keep_builds'] = len(self.hub.catalog['publications'])
        policy_path.write_text(json.dumps(settings))
        arguments, automatic = self.prepare()
        self.invoke(arguments, automatic)
        automatic.start.assert_not_called()
        automatic.finish.assert_not_called()
        self.assertFalse(self.hub.deletions or self.ghcr.deletions)
        self.assertTrue(json.loads((self.directory / 'result.json').read_text())['completed'])

    def test_changed_confirmation_never_records_intent_or_deletes(self):
        arguments, automatic = self.prepare()
        arguments[-1] = '0' * 64
        with self.assertRaisesRegex(ValueError, 'unchanged reviewed preview'):
            self.invoke(arguments, automatic)
        automatic.start.assert_not_called()
        self.assertFalse(self.hub.deletions or self.ghcr.deletions)

    def test_durable_record_failure_prevents_any_delete(self):
        arguments, automatic = self.prepare()
        automatic.start.side_effect = RuntimeError('Deployment API unavailable')
        with self.assertRaises(RuntimeError):
            self.invoke(arguments, automatic)
        self.assertFalse(self.hub.deletions or self.ghcr.deletions)

    def test_registry_failure_marks_attempt_failed_and_keeps_requested_evidence(self):
        arguments, automatic = self.prepare()
        call = self.hub.run
        def fail(*args):
            if args[:2] == ('manifest', 'delete'):
                raise sp.CalledProcessError(1, args, stderr='Registry unavailable')
            return call(*args)
        self.hub.run = fail
        with self.assertRaises(sp.CalledProcessError):
            self.invoke(arguments, automatic)
        automatic.finish.assert_called_once_with(REPOSITORY, 99, 'failure')
        result = json.loads((self.directory / 'result.json').read_text())
        self.assertFalse(result['completed'])
        self.assertEqual(result['registries'][0]['attempts'][0]['status'], 'requested')


if __name__ == '__main__':
    unittest.main()
