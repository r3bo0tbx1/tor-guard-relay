"""Exercise signed previews and disposable offline OCI recovery."""
import copy
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from test_rebuild_retention import NOW, POLICY, digest, load

fleet = load('fleet_reports', 'scripts/release/fleet_reports.py')
recovery = load('registry_recovery', 'scripts/release/registry_recovery.py')


@unittest.skipUnless(shutil.which('ssh-keygen'), 'OpenSSH required')
class SignedFleetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        key = Path(tmp.name) / 'report'
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)], check=True)
        public = ' '.join(key.with_suffix('.pub').read_text().split()[:2])
        engine = digest('engine')[7:]
        self.roster = [{'engine_id_sha256': engine, 'public_key': public, 'url': 'https://example.invalid/report'}]
        self.policy = dict(POLICY, deletion_paused=True, protected_image_ids=[digest('rollback')])
        self.envelope = fleet.sign({'schema': 1, 'owner': 'fixture', 'engine_id_sha256': engine,
                                    'relay_containers': 1, 'deployment_review_complete': False,
                                    'observed_at': NOW.isoformat(), 'protected_digests': [digest('index')],
                                    'protected_image_ids': [digest('container')]}, key)

    def test_verified_reports_only_add_protection(self):
        before = copy.deepcopy(self.policy)
        with mock.patch.object(fleet, 'transfer', return_value=self.envelope):
            plan = fleet.preview(self.policy, self.roster, 1, 'fixture', NOW)
        self.assertEqual(before, self.policy)
        self.assertTrue(plan['deletion_paused'])
        self.assertFalse(plan['deployment_review_complete'])
        self.assertEqual(set(plan['protected_image_ids']), {digest('rollback'), digest('container')})

    def test_missing_duplicate_mismatched_or_tampered_reports_fail(self):
        with mock.patch.object(fleet, 'transfer', return_value=self.envelope):
            for roster in ([], self.roster * 2, [dict(self.roster[0], engine_id_sha256='f' * 64)]):
                with self.assertRaises(ValueError):
                    fleet.preview(self.policy, roster, 2 if len(roster) == 2 else 1, 'fixture', NOW)
            self.envelope['report']['relay_containers'] += 1
            with self.assertRaises(subprocess.CalledProcessError):
                fleet.preview(self.policy, self.roster, 1, 'fixture', NOW)

    def test_reject_redirects_and_insecure_endpoints(self):
        with mock.patch.object(fleet.http.client, 'HTTPSConnection') as conn:
            for url in ('http://example.invalid', 'https://example.invalid/redirect'):
                conn.return_value.getresponse.return_value.status = 302
                with self.assertRaises(ValueError):
                    fleet.transfer({'url': url, 'token': 'example'})
            conn.assert_called_once()


class RecoveryTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('regctl'), 'regctl required')
    def test_offline_restore_and_corruption(self):
        fixture = load('fixture', 'scripts/testing/promotion-rehearsal.py')
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            client = recovery.Client()
            ref = f'ocidir://{work}/local:backup'
            refs = []
            for arch in ('amd64', 'arm64'):
                source = work / arch
                fixture.fixture(source, 'stable', arch)
                image = f'ocidir://{work}/source-{arch}:fixture'
                client.run('image', 'import', image, str(source / 'image.tar'))
                refs.extend(['--ref', image])
            client.run('index', 'create', ref, *refs)
            root = client.run('image', 'digest', ref)
            layout = work / ('hub-' + root[7:])
            (work / 'local').rename(layout)
            rows = [{'registry': name, 'batch_roots': [], 'manifest_targets': [], 'package_targets': []}
                    for name in ('fixture/onion-relay', 'ghcr.io/fixture/onion-relay')]
            rows[0].update(batch_roots=[root], manifest_targets=[root])
            plan = dict(registries=rows, plan_sha256='a' * 64, completed=False, deletion_paused=True)
            result = recovery.recover(plan, work, 'fixture', offline=True)
            self.assertEqual(result['restored'][0]['digest'], root)
            doc = json.loads((layout / 'blobs/sha256' / root[7:]).read_bytes())
            self.assertEqual(len(doc['manifests']), 2)
            child = json.loads((layout / 'blobs/sha256' / doc['manifests'][1]['digest'][7:]).read_bytes())
            (layout / 'blobs/sha256' / child['layers'][0]['digest'][7:]).write_bytes(b'corrupt')
            with self.assertRaisesRegex(ValueError, 'Corrupt'):
                recovery.recover(plan, work, 'fixture', offline=True)
