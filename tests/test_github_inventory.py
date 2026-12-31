"""Rehearse three enrolled hosts with temporary keys, Docker fixtures and no network."""
import base64
import copy
from datetime import timedelta
import io
import json
import os
from pathlib import Path
import shlex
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


@unittest.skipUnless(os.name == 'posix' and shutil.which('ssh-keygen') and shutil.which('systemd-creds'),
                     'Linux, OpenSSH and systemd-creds required')
class GitHubFleetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.root = Path(temp.name)
        self.addCleanup(temp.cleanup)
        self.contents = Contents()
        requests = mock.patch.object(github, 'request', side_effect=self.contents)
        self.request = requests.start()
        self.addCleanup(requests.stop)
        secret = self.root / 'host.secret'
        credential = mock.patch.dict(os.environ, RELAY_FLEET_READ_TOKEN='reader',
                                     SYSTEMD_CREDENTIAL_SECRET=str(secret))
        credential.start()
        self.addCleanup(credential.stop)
        tool = shutil.which('systemd-creds')
        version = subprocess.check_output([tool, '--version'], text=True).split()[1]
        if os.geteuid() != 0 and int(version.split('.')[0]) >= 256:
            if not shutil.which('fakeroot'):
                self.fail('Install fakeroot to test host credentials with systemd 256+')
            wrapper = self.root / 'systemd-creds'
            wrapper.write_text(f'#!/bin/sh\nexec fakeroot -- {shlex.quote(tool)} "$@"\n')
            wrapper.chmod(0o700)
            os.environ['PATH'] = str(self.root) + os.pathsep + os.environ['PATH']
            subprocess.run(['systemd-creds', 'setup'], check=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE)
            secret.chmod(0o400)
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
            installer.install(root, slot, report, lambda: 'github_pat_fixture_' + slot)
        self.assertTrue((self.root / 'host.secret').is_file())
        conf = root / 'etc/relay-report'
        row = installer.read_enrollment(conf / 'config.json.cred')
        self.assertEqual(row['slot'], slot)
        self.assertEqual(row['github_repository'], f'{OWNER}/{EXPECTED[slot]}')
        runtime = root / 'run/credentials/relay-inventory.service'
        runtime.mkdir(mode=0o700, parents=True)
        for name in ('config.json', 'github.token'):
            self.assertFalse((conf / name).exists())
            encrypted = conf / (name + '.cred')
            self.assertEqual(encrypted.stat().st_mode & 0o777, 0o600)
            subprocess.run(['systemd-creds', 'decrypt', '--name=' + name, str(encrypted),
                            str(runtime / name)], check=True)
            (runtime / name).chmod(0o400)
        self.assertEqual(json.loads((runtime / 'config.json').read_text()), row)
        return report, row, conf / 'signing', runtime / 'github.token'

    def preview(self, roster):
        return fleet.preview(self.policy, roster, 3, OWNER, NOW)

    def guard(self, roster, enabled='true', **settings):
        env = dict(RELAY_FLEET_ENGINE_COUNT='3', RELAY_FLEET_ROSTER=json.dumps(roster),
                   RELAY_FLEET_READ_TOKEN='reader', RELAY_RETENTION_ENABLED=enabled)
        env.update(settings)
        with mock.patch.dict(os.environ, env):
            guard = fleet.FleetGuard(self.policy, OWNER)
            self.assertNotIn('RELAY_FLEET_ROSTER', os.environ)
            self.assertNotIn('RELAY_FLEET_READ_TOKEN', os.environ)
            return guard

    def test_live_authorization_preserves_pins_and_requires_both_switches(self):
        hosts = [self.enroll(slot) for slot in EXPECTED]
        for host in hosts:
            fleet.send_github(*host)
        roster = [host[1] for host in hosts]
        self.assertTrue(self.guard(roster).snapshot(NOW)['deletion_paused'])
        self.policy['deletion_paused'] = False
        for setting in ('', 'false', 'TRUE', '1'):
            self.assertTrue(self.guard(roster, setting).snapshot(NOW)['deletion_paused'])
        guard = self.guard(roster)
        plan = guard.snapshot(NOW)
        self.assertFalse(plan['deletion_paused'])
        self.assertTrue(plan['deployment_review_complete'])
        self.assertEqual(len(plan['protected_image_ids']), 6)
        self.assertIn(digest('rollback'), plan['protected_digests'])
        self.assertFalse(self.policy['deployment_review_complete'])
        self.assertNotIn(OWNER + '/', json.dumps(plan))
        self.assertNotIn('ssh-ed25519', json.dumps(plan))
        guard.recheck(plan, NOW + timedelta(hours=12))
        with self.assertRaisesRegex(ValueError, '12 hours'):
            guard.recheck(plan, NOW + timedelta(hours=12, seconds=1))
        hosts[1][0]['observed_at'] = (NOW + timedelta(seconds=1)).isoformat()
        hosts[1][0]['protected_image_ids'].append(digest('rollback-added'))
        fleet.send_github(*hosts[1])
        with self.assertRaisesRegex(ValueError, 'changed'):
            guard.recheck(plan, NOW + timedelta(seconds=2))

    def test_no_live_fallback_to_stored_review_or_alternate_identity(self):
        self.policy.update(deletion_paused=False, deployment_review_complete=True, deployment_reviewed_at=NOW.isoformat())
        hosts = [self.enroll(slot) for slot in EXPECTED]
        for host in hosts:
            fleet.send_github(*host)
        roster = [host[1] for host in hosts]
        for invalid in ({'RELAY_FLEET_ENGINE_COUNT': ''}, {'RELAY_FLEET_ENGINE_COUNT': '2'},
                        {'RELAY_FLEET_READ_TOKEN': ''}, {'RELAY_FLEET_ROSTER': 'bad'},
                        {'RELAY_FLEET_ROSTER': '[{"url":"https://example.invalid"}]'}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.guard(roster, **invalid).snapshot(NOW)
        swapped = copy.deepcopy(roster)
        swapped[0]['public_key'], swapped[1]['public_key'] = swapped[1]['public_key'], swapped[0]['public_key']
        with self.assertRaisesRegex(ValueError, 'verification failed'):
            self.guard(swapped).snapshot(NOW)
        self.contents.files.pop(roster[-1]['github_repository'])
        with self.assertRaisesRegex(ValueError, 'verification failed'):
            self.guard(roster).snapshot(NOW)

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
        report, row, key, _ = self.enroll('02')
        root = self.root / '02'
        encrypted = key.parent / 'github.token.cred'
        before = encrypted.read_bytes()
        installer.install(root, '02', report, lambda: self.fail('token requested'))
        self.assertEqual(encrypted.read_bytes(), before)
        installer.install(root, '02', report, lambda: 'github_pat_rotated', True)
        self.assertNotEqual(encrypted.read_bytes(), before)
        rotated = subprocess.check_output(['systemd-creds', 'decrypt', '--name=github.token', str(encrypted), '-'])
        self.assertEqual(rotated.strip(), b'github_pat_rotated')
        for path in (key, encrypted):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ValueError):
            installer.install(root, '02', dict(report, engine_id_sha256='0' * 64), lambda: '')
        with self.assertRaisesRegex(ValueError, 'Enrollment changed'):
            installer.install(root, '01', report, lambda: self.fail('requested token for another slot'))
        with self.assertRaisesRegex(ValueError, 'Enrollment changed'):
            installer.install(root, '02', report, lambda: self.fail('unexpected token prompt'),
                              repository=OWNER + '/another-repository')
        self.assertEqual(installer.read_enrollment(key.parent / 'config.json.cred'), row)
        units = root / 'etc/systemd/system'
        service = (units / 'relay-inventory.service').read_text()
        for name in ('config.json', 'github.token'):
            self.assertIn(f'LoadCredentialEncrypted={name}:/etc/relay-report/{name}.cred', service)
            self.assertIn('%d/' + name, service)
        if shutil.which('systemd-analyze'):
            subprocess.run(['systemd-analyze', 'verify', *map(str, units.glob('relay-inventory.*'))], check=True)
        subprocess.run(['/usr/bin/python3', '-BEs', 'fleet_reports.py', 'send', '--help'],
                       cwd=root / 'usr/local/lib/relay-inventory', stdout=subprocess.DEVNULL, check=True)

    def test_bad_credentials_and_plaintext_enrollment_fail_closed(self):
        report, _, key, _ = self.enroll('01')
        root, conf = self.root / '01', key.parent
        encrypted = conf / 'github.token.cred'
        original = encrypted.read_bytes()
        with mock.patch.dict(os.environ, SYSTEMD_CREDENTIAL_SECRET=str(self.root / 'other.secret')):
            with self.assertRaises(subprocess.CalledProcessError):
                installer.install(root, '01', report, lambda: self.fail('token requested'), True)
        with mock.patch.dict(os.environ, SYSTEMD_CREDENTIAL_SECRET=str(self.root)):
            with self.assertRaises(subprocess.CalledProcessError):
                installer.encrypt_credential(encrypted, b'fixture')
        (conf / 'github.token').touch()
        with self.assertRaisesRegex(ValueError, 'Legacy plaintext'):
            installer.install(root, '01', report, lambda: self.fail('token requested'))
        self.assertEqual(encrypted.read_bytes(), original)


class GitHubTransportTests(unittest.TestCase):
    def test_installer_does_not_print_enrollment(self):
        with mock.patch.dict(os.environ), mock.patch.object(installer.sys, 'argv', ['install', '--slot', '01']), \
                mock.patch.object(installer.os, 'geteuid', return_value=0, create=True), \
                mock.patch.object(installer.os, 'umask'), mock.patch.object(installer, 'Path'), \
                mock.patch.object(installer.shutil, 'which'), mock.patch.object(installer, 'subprocess') as commands, \
                mock.patch.object(installer, 'install', return_value={'github_repository': 'fixture/private'}), \
                mock.patch.object(installer.sys, 'stdout', new_callable=io.StringIO) as output:
            commands.check_output.return_value = b'{}'
            installer.main()
        self.assertIn('GITHUB-FLEET.md', output.getvalue())
        self.assertNotIn('fixture/private', output.getvalue())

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
