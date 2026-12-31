"""Rehearse three enrolled hosts with temporary keys, Docker fixtures and no network."""
import base64
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from test_rebuild_retention import NOW, POLICY, digest, load

fleet = load('inventory_fleet', 'scripts/release/fleet_reports.py')
installer = load('installer', 'scripts/utilities/install-relay-inventory.py')
collector = load('collector', 'scripts/utilities/relay-image-protection.py')
github = fleet.github
OWNER = installer.OWNER
EXPECTED = {'01': 'fixture-alpha', '02': 'fixture-beta', '03': 'fixture-gamma'}


class Contents:
    def __init__(self):
        self.files = {}
        self.writes = 0

    def __call__(self, path, token, payload=None, *, allow_missing=False):
        repo, _, file = path.removeprefix('/repos/').partition('/contents/')
        slot = next(slot for slot, name in EXPECTED.items() if repo == f'{OWNER}/{name}')
        assert token in ('reader', 'github_pat_fixture_' + slot)
        if not file:
            return dict(private=True, visibility='private', full_name=repo, archived=False, fork=False,
                        default_branch='main')
        if payload is None:
            assert file == 'inventory.json?ref=main'
            if allow_missing and repo not in self.files:
                return None
            return self.files[repo]
        assert token != 'reader' and file == 'inventory.json' and payload['branch'] == 'main'
        if repo in self.files:
            assert payload['sha'] == self.files[repo]['sha']
        else:
            assert 'sha' not in payload
        self.writes += 1
        content = payload['content']
        self.files[repo] = dict(content=content, type='file', path=file, encoding='base64',
                                sha=f'{self.writes:040x}', size=len(base64.b64decode(content)))
        return {'content': self.files[repo]}


@unittest.skipUnless(os.name == 'posix' and shutil.which('ssh-keygen'), 'Linux and OpenSSH required')
class GitHubFleetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.root = Path(temp.name)
        self.addCleanup(temp.cleanup)
        self.contents = Contents()
        requests = mock.patch.object(github, 'request', side_effect=self.contents)
        self.request = requests.start()
        self.addCleanup(requests.stop)
        credential = mock.patch.dict(os.environ, RELAY_FLEET_READ_TOKEN='reader')
        credential.start()
        self.addCleanup(credential.stop)
        self.policy = dict(POLICY, deletion_paused=True, protected_digests=[digest('rollback')])

    def enroll(self, slot):
        def docker(*args):
            if args[0] == 'info':
                return 'private-engine-' + slot
            if args[0] == 'ps':
                self.assertEqual(args[1:], ('-aq',))
                return 'running stopped'
            if args[0] == 'inspect':
                return json.dumps(digest(slot + args[-1]))
            self.assertEqual(args[:2], ('image', 'inspect'))
            return json.dumps({'id': args[-1], 'tags': [], 'digests': [OWNER + '/onion-relay@' + digest(slot)],
                               'source': None})

        report = collector.collect(docker, OWNER)
        report['observed_at'] = NOW.strftime('%Y-%m-%dT%H:%M:%SZ')
        root = self.root / slot
        with mock.patch.object(installer.sys.stdin, 'isatty', return_value=True), \
                mock.patch.object(installer.getpass, 'getpass', return_value=f'{OWNER}/{EXPECTED[slot]}'):
            row = installer.install(root, slot, report, lambda: 'github_pat_fixture_' + slot)
        self.assertEqual(row['slot'], slot)
        self.assertEqual(row['github_repository'], f'{OWNER}/{EXPECTED[slot]}')
        conf = root / 'etc/relay-report'
        return report, row, conf / 'signing', conf / 'github.token'

    def preview(self, roster):
        return fleet.preview(self.policy, roster, 3, OWNER, NOW)

    def test_create_refresh_and_read_all_three(self):
        hosts = [self.enroll(slot) for slot in ('01', '02', '03')]
        roster = [host[1] for host in hosts]
        for host in hosts:
            fleet.send_github(*host)
            fleet.send_github(*host)
        self.assertEqual(self.contents.writes, 3)
        self.assertNotIn('private-engine-', str(roster))
        self.assertNotIn('github_pat_', str(roster))
        result = self.preview(roster)
        self.assertEqual(len(result['protected_image_ids']), 6)
        self.assertEqual(len(result['protected_digests']), 4)
        self.assertIn(digest('rollback'), result['protected_digests'])
        self.assertTrue(result['deletion_paused'])
        self.assertFalse(result['deployment_review_complete'])
        report, row, key, token = hosts[0]
        earlier = copy.deepcopy(report)
        report['observed_at'] = '2026-10-10T01:00:00Z'
        fleet.send_github(*hosts[0])
        self.assertEqual(self.contents.writes, 4)
        with self.assertRaises(ValueError):
            fleet.send_github(earlier, row, key, token)
        with self.assertRaises(ValueError):
            self.preview(roster)
        with self.assertRaises(ValueError):
            self.preview(roster[:2])
        self.request.reset_mock()
        for change in ({'slot': '02'}, {'github_repository': roster[1]['github_repository']},
                       {'github_repository': 'other/private'}, {'slot': '04'}):
            with self.assertRaises(ValueError):
                self.preview([dict(roster[0], **change), *roster[1:]])
        self.request.assert_not_called()
        self.assertEqual(self.contents.writes, 4)

    def test_wrong_owner_repo_engine_and_empty_inventory_fail_before_writing(self):
        report, row, key, token = self.enroll('01')
        for repo in ('someone/fixture-alpha', OWNER + '/tor-guard-relay', OWNER + '/fixture-beta?',
                     OWNER + '/..', OWNER + '/repo.git', OWNER + '/fixture-gamma/extra'):
            with self.assertRaises(ValueError):
                fleet.send_github(report, dict(row, github_repository=repo), key, token)
        for change in ({'relay_containers': 0}, {'engine_id_sha256': 'a' * 64}, {'environment': {}}):
            with self.assertRaises(ValueError):
                fleet.send_github(dict(report, **change), row, key, token)
        token.chmod(0o644)
        with self.assertRaises(ValueError):
            fleet.send_github(report, row, key, token)
        self.request.assert_not_called()

    def test_installer_preserves_key_and_rejects_engine_changes(self):
        report, row, key, token = self.enroll('02')
        root = self.root / '02'
        self.assertEqual(installer.install(root, '02', report, lambda: self.fail('token requested')), row)
        self.assertEqual(installer.install(root, '02', report, lambda: 'github_pat_rotated', True), row)
        self.assertEqual(token.read_text().strip(), 'github_pat_rotated')
        for path in (key, token):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ValueError):
            installer.install(root, '02', dict(report, engine_id_sha256='0' * 64), lambda: '')
        with self.assertRaisesRegex(ValueError, 'Enrollment changed'):
            installer.install(root, '01', report, lambda: self.fail('requested token for another slot'))
        with self.assertRaisesRegex(ValueError, 'Enrollment changed'):
            installer.install(root, '02', report, lambda: self.fail('unexpected token prompt'),
                              repository=OWNER + '/another-repository')
        self.assertEqual(json.loads((key.parent / 'config.json').read_text()), row)
        units = root / 'etc/systemd/system'
        if shutil.which('systemd-analyze'):
            subprocess.run(['systemd-analyze', 'verify', *map(str, units.glob('relay-inventory.*'))], check=True)
        subprocess.run(['/usr/bin/python3', '-BEs', 'fleet_reports.py', 'send', '--help'],
                       cwd=root / 'usr/local/lib/relay-inventory', stdout=subprocess.DEVNULL, check=True)


class GitHubTransportTests(unittest.TestCase):
    def test_repository_path_is_scoped_to_the_project_owner(self):
        github.validate_repository('fixture/private_01.example', 'fixture')
        for repo in ('other/repo', 'fixture/tor-guard-relay', 'fixture/../repo', 'fixture/repo.git',
                     'fixture/name?ref=main', 'fixture/name#ref', 'fixture/%2f', 'fixture/' + 'x' * 101):
            with self.assertRaises(ValueError):
                github.validate_repository(repo, 'fixture')

    def test_first_write_uses_contents_api_and_checks_readback(self):
        repo = OWNER + '/fixture-alpha'
        metadata = dict(private=True, visibility='private', full_name=repo, archived=False, fork=False,
                        default_branch='main')
        envelope = {'report': {'schema': 1}, 'signature': 'fixture'}
        raw = fleet.canonical(envelope)
        item = dict(path='inventory.json', type='file', encoding='base64', size=len(raw),
                    content=base64.encodebytes(raw).decode(), sha='a' * 40)
        with mock.patch.object(github.http.client, 'HTTPSConnection') as connect:
            conn = connect.return_value
            for changed in (False, True):
                responses = [(200, metadata), (404, {}), (201, {'content': item}), (200, metadata),
                             (200, dict(item, sha='b' * 40) if changed else item)]
                conn.getresponse.side_effect = [mock.Mock(status=status, read=mock.Mock(return_value=json.dumps(body).encode()))
                                                for status, body in responses]
                if changed:
                    with self.assertRaisesRegex(ValueError, 'read-back'):
                        github.write(repo, OWNER, 'writer', envelope, self.fail)
                else:
                    github.write(repo, OWNER, 'writer', envelope, self.fail)
                calls = conn.request.call_args_list[-5:]
                self.assertEqual([c.args[0] for c in calls], ['GET', 'GET', 'PUT', 'GET', 'GET'])
                self.assertEqual(calls[2].args[1], '/repos/' + repo + '/contents/inventory.json')
                self.assertEqual(calls[2].kwargs['headers']['Authorization'], 'Bearer writer')
                payload = json.loads(calls[2].kwargs['body'])
                self.assertEqual(base64.b64decode(payload['content']), raw)
                self.assertNotIn('sha', payload)

    def test_private_repository_required_before_accessing_contents(self):
        repo = OWNER + '/fixture-alpha'
        metadata = dict(private=True, visibility='private', full_name=repo, archived=False, fork=False,
                        default_branch='main')
        for change in ({'private': False}, {'visibility': 'public'}, {'full_name': 'other/repo'},
                       {'archived': True}, {'fork': True}, {'default_branch': 'development'}):
            with mock.patch.object(github, 'request', return_value=dict(metadata, **change)) as api:
                with self.assertRaises(ValueError):
                    github.read(repo, OWNER, 'reader')
                api.assert_called_once()

    def test_redirect_access_denied_conflict_and_outage_never_retry_blindly(self):
        for code in (301, 401, 403, 404, 409, 422, 429, 503):
            with mock.patch.object(github.http.client, 'HTTPSConnection') as connect:
                conn = connect.return_value
                conn.getresponse.return_value.status = code
                with self.assertRaises(ValueError):
                    github.request('/repos/fixture/test/contents/inventory.json', 'private_token', {})
                connect.assert_called_once_with('api.github.com', timeout=20)
                conn.request.assert_called_once()
                self.assertEqual(conn.request.call_args.args[0], 'PUT')
                conn.close.assert_called_once()
