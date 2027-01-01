"""Exercise signed previews and disposable offline OCI recovery."""
import copy
import hashlib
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


class AttestationLayoutTests(unittest.TestCase):
    def blob(self, doc):
        raw = json.dumps(doc).encode()
        identity = hashlib.sha256(raw).hexdigest()
        (self.blobs / identity).write_bytes(raw)
        return {'mediaType': doc.get('mediaType', 'application/vnd.oci.empty.v1+json'),
                'digest': 'sha256:' + identity, 'size': len(raw)}

    def index(self, manifests, tag):
        desc = self.blob(dict(schemaVersion=2, mediaType=recovery.OCI_INDEX, manifests=manifests))
        return dict(desc, annotations={recovery.REF_NAME: tag})

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.layout = Path(tmp.name)
        self.blobs = self.layout / 'blobs/sha256'
        self.blobs.mkdir(parents=True)
        children, self.refs = [], []
        for arch in ('amd64', 'arm64'):
            subject = self.blob(dict(schemaVersion=2, mediaType='application/vnd.oci.image.manifest.v1+json',
                                     config=self.blob(dict(architecture=arch)), layers=[]))
            attestation = self.blob(dict(schemaVersion=2, mediaType=subject['mediaType'], subject=subject,
                                         artifactType=recovery.ATTESTATION, config=self.blob({}),
                                         layers=[self.blob(dict(predicate=arch))]))
            children.extend([subject, attestation])
            self.refs.append(self.index([dict(attestation, artifactType=recovery.ATTESTATION)],
                                        subject['digest'].replace(':', '-')))
        self.children = children
        self.root = self.index(children, 'backup')

    def verify(self, entries, tag='backup'):
        (self.layout / 'index.json').write_text(json.dumps({'manifests': entries}))
        return recovery.verify(self.layout, self.root['digest'], tag)

    def test_only_the_named_graph_counts_towards_recovery(self):
        expected = {item['digest'] for item in [self.root, *self.children]}
        self.assertEqual(self.verify([*self.refs, self.root]), expected)
        self.assertEqual(self.verify([self.root]), expected)
        restored = dict(self.root, annotations={recovery.REF_NAME: 'restored'})
        self.assertEqual(self.verify([restored, *self.refs], 'restored'), expected)

    def test_reject_unrelated_or_ambiguous_entries(self):
        other = self.index([], 'sha256-' + '0' * 64)
        wrong = dict(self.root, annotations={recovery.REF_NAME: 'other'})
        for entries in (self.refs, [wrong], [self.root, wrong], [self.root, self.root],
                        [self.root, self.refs[0], self.refs[0]], [self.root, other],
                        [dict(self.root, digest=digest('other-root'))]):
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                self.verify(entries)

    def test_reject_empty_duplicate_foreign_or_cross_architecture_referrers(self):
        name = self.refs[0]['annotations'][recovery.REF_NAME]
        own = dict(self.children[1], artifactType=recovery.ATTESTATION)
        other = dict(self.children[3], artifactType=recovery.ATTESTATION)
        for refs in ([], [own, own], [other], [dict(own, digest=digest('foreign'))],
                     [dict(own, artifactType='unknown')], [dict(own, size=0)]):
            with self.subTest(refs=refs), self.assertRaises(ValueError):
                self.verify([self.root, self.index(refs, name)])

    def test_reject_corrupted_referrer_index(self):
        path = self.blobs / self.refs[0]['digest'][7:]
        path.write_bytes(b'x' * path.stat().st_size)
        with self.assertRaisesRegex(ValueError, 'Corrupt'):
            self.verify([self.root, *self.refs])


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
            rows = [{'registry': name, 'batch_roots': [], 'manifest_targets': [], 'package_targets': []}
                    for name in ('fixture/onion-relay', 'ghcr.io/fixture/onion-relay')]
            rows[0].update(batch_roots=[root], manifest_targets=[root])
            rows[1].update(batch_roots=[root], package_targets=[dict(digest=root, id=25, tags=[])])
            plan = dict(registries=rows, plan_sha256='a' * 64, completed=False, deletion_paused=False)
            sources = {row['registry'] + '@' + root for row in rows}

            def local_copy(*args):
                if args[:2] == ('image', 'copy') and not args[-2].startswith('ocidir://'):
                    sources.remove(args[-2])
                    args = (*args[:-2], ref, args[-1])
                self.assertTrue(args[-1].startswith('ocidir://'))
                return client.run(*args)

            upload = work / 'upload'
            with mock.patch.object(recovery, 'Client') as transport:
                transport.return_value.run.side_effect = local_copy
                recovery.recover(plan, upload, 'fixture')
            self.assertFalse(sources)
            archive = shutil.make_archive(str(work / 'recovery'), 'zip', upload)
            work = work / 'download'
            shutil.unpack_archive(archive, work)
            layout = work / ('hub-' + root[7:])
            result = recovery.recover(plan, work, 'fixture', offline=True)
            self.assertEqual(len(result['restored']), 2)
            self.assertEqual(result['restored'][0]['digest'], root)
            with self.assertRaisesRegex(ValueError, 'unapplied'):
                recovery.recover(dict(plan, interrupted=True), work, 'fixture', offline=True)
            rows[1]['package_targets'].append(dict(digest=digest('uncovered'), id=26, tags=[]))
            with self.assertRaisesRegex(ValueError, 'Incomplete recovery'):
                recovery.recover(plan, work, 'fixture', offline=True)
            rows[1]['package_targets'].pop()
            doc = json.loads((layout / 'blobs/sha256' / root[7:]).read_bytes())
            self.assertEqual(len(doc['manifests']), 2)
            child = json.loads((layout / 'blobs/sha256' / doc['manifests'][1]['digest'][7:]).read_bytes())
            (layout / 'blobs/sha256' / child['layers'][0]['digest'][7:]).write_bytes(b'corrupt')
            with self.assertRaisesRegex(ValueError, 'Corrupt'):
                recovery.recover(plan, work, 'fixture', offline=True)
