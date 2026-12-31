"""Exercise archival and expiry with no live API calls."""
import copy
import json
from pathlib import Path
import subprocess as sp
import sys
import tempfile
import unittest
from unittest import mock

from test_rebuild_retention import Builds, collect

archive = collect.archive
REPO = 'fixture/tor-guard-relay'


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.release = {'id': 10, 'head_sha': 'a' * 40, 'updated_at': '2025-01-15T00:00:00Z',
                        'status': 'completed', 'conclusion': 'success', 'path': '.github/workflows/release.yml'}
        self.audit = {'id': 20, 'event': 'workflow_run', 'head_sha': self.release['head_sha'],
                      'created_at': '2025-01-15T01:00:00Z', 'status': 'completed', 'conclusion': 'success',
                      'path': '.github/workflows/security.yml'}
        self.rows = Builds().catalog['current'] + Builds('fixture/onion-relay').catalog['current']
        self.entry = archive.publication(REPO, self.release, self.audit, self.rows)
        self.record = {'creator': {'login': 'github-actions[bot]'}, 'task': archive.TASK,
                       'environment': archive.TASK, 'sha': self.release['head_sha'],
                       'payload': {'schema': 1, 'sha256': archive.fingerprint(self.entry), 'publication': self.entry}}

    def test_untrusted_duplicate_or_corrupt_archive_stops_collection(self):
        for change in ({'creator': {'login': 'someone'}}, {'sha': 'b' * 40}, {'task': 'other'},
                       {'payload': dict(self.record['payload'], sha256='0' * 64)}, {}):
            records = [[{**self.record, **change}]] if change else [[self.record], [self.record]]
            with mock.patch.object(sp, 'check_output', return_value=json.dumps(records)):
                with self.assertRaises(ValueError):
                    archive.records(REPO)

    def test_bad_timestamp_or_partial_architecture_coverage(self):
        bad = copy.deepcopy(self.entry)
        arch = bad['rows'][0]['architectures']
        arch['arm64'] = arch['amd64']
        for entry in (bad, dict(self.entry, published_at='2025-02-30T00:00:00Z'),
                      dict(self.entry, rows=self.rows[:3])):
            with self.assertRaises(ValueError):
                archive.validate(entry, REPO)

    def test_store_once_and_reject_conflicting_evidence_before_writes(self):
        def create(args, **kwargs):
            body = json.loads(kwargs['input'])
            self.assertFalse(body['production_environment'])
            self.assertEqual(body['payload'], self.record['payload'])
            return json.dumps(dict(self.record, id=321))

        with mock.patch.object(archive, 'records', return_value={}), \
                mock.patch.object(sp, 'check_output', side_effect=create) as post, mock.patch.object(sp, 'run') as status:
            archive.remember(REPO, [self.entry])
            post.assert_called_once()
            status.assert_called_once()
        with mock.patch.object(sp, 'check_output', return_value=json.dumps([[self.record]])) as api:
            archive.remember(REPO, [self.entry])
            with self.assertRaises(ValueError):
                archive.remember(REPO, [dict(self.entry, audit_run=21)])
            self.assertTrue(all('POST' not in call.args[0] for call in api.call_args_list))

    def test_archive_requires_original_successful_followup_audit(self):
        self.assertEqual(collect.archived_audit(self.entry, self.release, {20: self.audit}), self.audit)
        for change in ({'path': 'other'}, {'conclusion': 'failure'}, {'head_sha': 'f' * 40},
                       {'created_at': '2025-01-14T00:00:00Z'}):
            with self.assertRaises(ValueError):
                collect.archived_audit(self.entry, self.release, {20: dict(self.audit, **change)})

    def test_expired_manifests_recovered_only_with_valid_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'ready').write_text(json.dumps({'publication_run': 10}))
            (root / 'current').write_text(json.dumps(self.rows))
            args = ['collect', '--repository', REPO, '--readiness', str(root / 'ready'),
                    '--current', str(root / 'current'), '--output', str(root / 'out')]
            with mock.patch.object(sys, 'argv', args), \
                    mock.patch.object(collect, 'evidence_runs', return_value=([self.release], [self.audit])), \
                    mock.patch.object(archive, 'records', return_value={10: self.entry}) as records, \
                    mock.patch.object(collect, 'original_ids', return_value=[]), \
                    mock.patch.object(sp, 'check_output', return_value='a' * 40), mock.patch.object(sp, 'run') as run:
                collect.main()
                self.assertEqual(json.loads((root / 'out').read_text())['publications'], [self.entry])
                self.assertEqual(run.call_args_list[0].args[0][:3], ['git', 'merge-base', '--is-ancestor'])
                records.return_value = {}
                with self.assertRaisesRegex(ValueError, 'was not collected'):
                    collect.main()
