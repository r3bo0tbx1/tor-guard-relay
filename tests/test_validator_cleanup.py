"""Verify candidate isolation and simulate GitHub publication without credentials."""
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_tor_source import ROOT, module

cleanup = module('validator_cleanup', ROOT / 'scripts/release/cleanup-renovate.py')
BASE, HEAD = 'a' * 40, 'b' * 40


class CandidateTests(unittest.TestCase):
    def setUp(self):
        self.manifest = {'dependencies': {'renovate': '45.60.0', 'tar': '8.2.3'},
                         'overrides': {'renovate': {'tar@>=8 <8.2.2': '$tar'}}}
        self.lock = {'lockfileVersion': 3, 'packages': {
            '': {'dependencies': self.manifest['dependencies'].copy()},
            'node_modules/renovate': {'version': '45.60.0', 'dependencies': {'tar': '8.2.3'},
                                      'integrity': 'validator', 'resolved': 'validator-url'},
            'node_modules/tar': {'version': '8.2.3', 'integrity': 'tar', 'resolved': 'tar-url'}}}
        self.deps = self.lock['packages']['node_modules/renovate']['dependencies']

    def test_requires_exact_upstream_fix_without_downgrades_or_major_changes(self):
        for value in ('8.1.12', '8.2.2', '9.0.0', '^8.2.3', '8.2.4-beta', None):
            self.deps['tar'] = value
            self.assertEqual(cleanup.candidates(self.manifest, self.lock), [])
        for value in ('8.2.3', '8.2.4'):
            self.deps['tar'] = value
            self.assertEqual(cleanup.candidates(self.manifest, self.lock), ['tar@>=8 <8.2.2'])

    def test_unknown_shared_and_removed_overrides_are_left_alone(self):
        for overrides in ({}, {'renovate': {'tar@7': '$tar'}},
                          {**self.manifest['overrides'], 'other': {'tar': '$tar'}}):
            self.assertEqual(cleanup.candidates({**self.manifest, 'overrides': overrides}, self.lock), [])

    def test_rejects_stale_lock_and_unexpected_package_content(self):
        for field in ('integrity', 'resolved', 'version'):
            changed = deepcopy(self.lock)
            changed['packages']['node_modules/tar'][field] = 'unexpected'
            with self.assertRaises(ValueError):
                cleanup.check_lock(self.lock, changed, self.manifest)
        self.lock['packages']['']['dependencies']['tar'] = '8.0.1'
        with self.assertRaises(ValueError):
            cleanup.candidates(self.manifest, self.lock)

    def test_removes_final_override_and_rechecks_lock(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(cleanup, 'ROOT', Path(tmp)):
            manifest, lock = Path(tmp) / cleanup.PACKAGE, Path(tmp) / cleanup.LOCK
            manifest.parent.mkdir(parents=True)
            manifest.write_text(json.dumps(self.manifest))
            lock.write_text(json.dumps(self.lock))

            def regenerate(args, **kwargs):
                self.assertIn('--ignore-scripts', args)
                self.assertIn('--package-lock-only', args)
                self.assertTrue(kwargs['check'])
                del self.lock['packages']['']['dependencies']['tar']
                lock.write_text(json.dumps(self.lock))

            with patch.object(cleanup.sp, 'run', side_effect=regenerate) as npm:
                self.assertEqual(cleanup.prepare(), cleanup.digest())
                self.assertEqual(json.loads(manifest.read_text()), {'dependencies': {'renovate': '45.60.0'}})
                self.assertIsNone(cleanup.prepare())
                npm.assert_called_once()


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.responses = [{'object': {'sha': BASE}},
                          {'workflow_runs': [{'conclusion': 'success', 'head_sha': BASE,
                                              'path': '.github/workflows/validate.yml'}]},
                          {'workflow_runs': [{'conclusion': 'success', 'head_sha': BASE,
                                              'path': 'dynamic/github-code-scanning/codeql'}]},
                          [], [], {'tree': {'sha': 'base-tree'}}, {'sha': 'new-tree'},
                          {'sha': HEAD}, {}, {'object': {'sha': BASE}}, {'object': {'sha': HEAD}},
                          {'html_url': 'https://fixture.invalid/pull/1'}]
        env = {'GITHUB_ACTIONS': 'true', 'GITHUB_EVENT_NAME': 'schedule', 'GITHUB_REF': 'refs/heads/main',
               'GH_TOKEN': 'fixture', 'GITHUB_REPOSITORY': 'owner/tor-guard-relay',
               'GITHUB_SHA': BASE, 'GITHUB_RUN_ID': '1'}
        def start(mock):
            self.addCleanup(mock.stop)
            return mock.start()
        start(patch.dict(os.environ, env))
        self.diff = start(patch.object(cleanup.sp, 'check_output', return_value=cleanup.PACKAGE + '\n' + cleanup.LOCK))
        self.api = start(patch.object(cleanup, 'api', side_effect=self.responses))
        self.expected = cleanup.digest()

    def test_writes_only_a_review_pr_for_two_verified_files(self):
        cleanup.publish(self.expected)
        writes = [call.args for call in self.api.call_args_list if len(call.args) > 1]
        self.assertEqual([path.rsplit('/', 1)[1] for path, body in writes], ['trees', 'commits', 'refs', 'pulls'])
        self.assertEqual([item['path'] for item in writes[0][1]['tree']], [cleanup.PACKAGE, cleanup.LOCK])
        self.assertEqual(writes[-1][1]['head'], cleanup.BRANCH)
        self.assertEqual(writes[-1][1]['base'], 'main')

    def test_denies_wrong_ref_event_fingerprint_and_extra_edits(self):
        for env in ({'GITHUB_EVENT_NAME': 'pull_request'}, {'GITHUB_REF': 'refs/heads/topic'}, {'GH_TOKEN': ''}):
            with patch.dict(os.environ, env), self.assertRaises(ValueError):
                cleanup.publish(self.expected)
        with self.assertRaises(ValueError):
            cleanup.publish('0' * 64)
        self.diff.return_value += '\nDockerfile'
        with self.assertRaises(ValueError):
            cleanup.publish(self.expected)
        self.api.assert_not_called()

    def test_failed_pending_or_missing_main_validation_blocks_writes(self):
        for index in (1, 2):
            run = self.responses[index]['workflow_runs'][0]
            for runs in ([], [{**run, 'conclusion': None}], [{**run, 'conclusion': 'failure'}],
                         [{**run, 'conclusion': 'cancelled'}], [{**run, 'head_sha': HEAD}]):
                self.api.side_effect = self.responses[:index] + [{'workflow_runs': runs}]
                cleanup.publish(self.expected)
        self.assertTrue(all(len(call.args) == 1 for call in self.api.call_args_list))

    def test_suppresses_duplicate_and_declined_proposals(self):
        for state in ('open', 'closed'):
            self.api.side_effect = self.responses[:3] + [[{'state': state,
                                     'body': f'<!-- validator-cleanup:{self.expected} -->'}]]
            cleanup.publish(self.expected)
        self.assertTrue(all(len(call.args) == 1 for call in self.api.call_args_list))

    def test_never_overwrites_a_foreign_branch_or_opens_against_stale_main(self):
        self.responses[4] = [{'ref': 'refs/heads/' + cleanup.BRANCH, 'object': {'sha': HEAD}}]
        self.responses[7] = {'tree': {'sha': 'other-tree'}}
        with self.assertRaisesRegex(ValueError, 'Refusing to overwrite'):
            cleanup.publish(self.expected)
        self.api.side_effect = [{'object': {'sha': HEAD}}]
        cleanup.publish(self.expected)
        self.assertFalse(any(call.args[0].endswith(('/pulls', '/refs')) for call in self.api.call_args_list))

    def test_workflow_requires_every_gate_before_the_writer_can_run(self):
        workflow = (ROOT / '.github/workflows/security.yml').read_text(encoding='utf-8')
        probe, writer = workflow.split('  validator-cleanup-pr:\n')
        probe = probe.split('  validator-cleanup:\n')[1]
        writer = writer.split('  source:\n')[0]
        self.assertNotIn('secrets.', probe)
        for check in ('npm audit', 'npm ls', 'validate-renovate.sh', 'unittest discover', 'git diff --check'):
            self.assertIn(check, probe)
        for job in ('validator-cleanup', 'source', 'published', 'tor-upstream', 'tor-update-pr'):
            self.assertIn(f"needs.{job}.result == 'success'", writer)
        self.assertLess(writer.index('test "$ACTUAL" = "$EXPECTED"'), writer.index('create-github-app-token'))
