"""Exercise resumable Docker Hub scans without registry credentials."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess as sp
import tempfile
import threading
import unittest
from unittest import mock

from test_rebuild_retention import NOW, rebuild

HUB = 'fixture/onion-relay'


class CacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name) / 'cache.json'
        self.outputs = self.cache.with_suffix('.outputs')
        env = mock.patch.dict(os.environ, GITHUB_OUTPUT=str(self.outputs), GITHUB_STEP_SUMMARY='')
        env.start()
        self.addCleanup(env.stop)
        self.bodies = {}
        for n in range(370):
            raw = (json.dumps({'schemaVersion': 2, 'manifests': [], 'n': n}) + '\n').encode()
            self.bodies['sha256:' + hashlib.sha256(raw).hexdigest()] = raw
        self.keys = list(self.bodies)
        self.gets, self.heads = [], []
        self.headers = 'Ratelimit-Remaining: 200;w=21600'
        self.fail_at = None

    def transport(self, command, **kwargs):
        _, kind, method, ref, *options = command
        self.assertEqual(kind, 'manifest')
        if method == 'head' and ref == HUB + ':latest':
            self.assertEqual(options, ['--format', 'raw-headers'])
            return self.headers
        key = ref.split('@')[1]
        if method == 'head':
            self.heads.append(key)
            return key
        self.assertEqual((method, options), ('get', ['--format', 'raw-body']))
        if len(self.gets) == self.fail_at:
            raise sp.CalledProcessError(1, command, stderr=b'rate limit exceeded [http 429]: TOOMANYREQUESTS')
        self.gets.append(key)
        return self.bodies[key]

    def scan(self, count):
        def planner(client, *args):
            return [client.manifest(HUB + '@' + key) for key in self.keys[:count]]
        with mock.patch.object(rebuild, 'plan_registry', side_effect=planner), \
                mock.patch.object(sp, 'check_output', side_effect=self.transport):
            return rebuild.plan_hub(rebuild.RetentionClient(), HUB, {}, {}, NOW, None, self.cache)

    @unittest.skipUnless(shutil.which('regctl'), 'requires regctl')
    def test_config_cache_uses_live_blob_heads_with_regctl(self):
        raw = b'{"architecture":"amd64"}\n'
        digest = 'sha256:' + hashlib.sha256(raw).hexdigest()
        requests = []

        class Registry(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                requests.append((self.command, self.path))
                self.send_response(200)
                self.send_header('Content-Length', str(len(raw)))
                self.send_header('Content-Type', 'application/octet-stream')
                self.send_header('Docker-Content-Digest', digest)
                self.end_headers()
                if self.command == 'GET':
                    self.wfile.write(raw)

            do_GET = do_HEAD

        with ThreadingHTTPServer(('127.0.0.1', 0), Registry) as server:
            host = f'127.0.0.1:{server.server_port}'
            client = rebuild.RetentionClient(host=f'reg={host},tls=disabled')
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                for _ in range(3):
                    self.assertEqual(client.verified_config(host + '/' + HUB, digest), json.loads(raw))
            finally:
                server.shutdown()
        self.assertEqual([verb for verb, path in requests if path.endswith(digest)], ['GET', 'HEAD', 'HEAD'])

    def test_config_cache_never_masks_drift_missing_headers_or_transport_errors(self):
        raw = b'{"architecture":"arm64"}'
        digest = 'sha256:' + hashlib.sha256(raw).hexdigest()
        client = rebuild.RetentionClient()
        with mock.patch.object(sp, 'check_output', return_value=raw) as get, \
                mock.patch.object(client, 'run', return_value='') as head:
            client.verified_config(HUB, digest)
            client.verified_config('ghcr.io/' + HUB, digest)
            client.verified_config(HUB, digest)
            self.assertEqual(get.call_count, 3)
            head.assert_called_once()
            get.return_value = b'{}'
            with self.assertRaisesRegex(ValueError, 'config bytes'):
                client.verified_config(HUB, digest)
            head.return_value = 'Docker-Content-Digest: ' + self.keys[0]
            with self.assertRaisesRegex(ValueError, 'HEAD digest'):
                client.verified_config(HUB, digest)
            head.side_effect = sp.CalledProcessError(1, [], stderr='[http 429]')
            with self.assertRaises(sp.CalledProcessError):
                client.verified_config(HUB, digest)

    @unittest.skipUnless(shutil.which('regctl'), 'requires regctl')
    def test_regctl_resumes_against_loopback_registry(self):
        bodies = self.bodies
        keys = self.keys[:5]
        requests = []

        class Registry(BaseHTTPRequestHandler):
            remaining = 22

            def log_message(self, *args):
                pass

            def do_HEAD(self):
                ref = self.path.rsplit('/', 1)[-1]
                key = keys[0] if ref == 'latest' else ref
                if key not in bodies:
                    self.send_error(404)
                    return
                body = bodies[key]
                requests.append((self.command, ref))
                self.send_response(200)
                self.send_header('Content-Type', 'application/vnd.oci.image.index.v1+json')
                self.send_header('Docker-Content-Digest', 'sha256:' + hashlib.sha256(body).hexdigest())
                self.send_header('Content-Length', str(len(body)))
                self.send_header('RateLimit-Remaining', f'{Registry.remaining};w=21600')
                self.end_headers()
                if self.command == 'GET':
                    Registry.remaining -= 1
                    self.wfile.write(body)

            do_GET = do_HEAD

        with ThreadingHTTPServer(('127.0.0.1', 0), Registry) as server:
            host = f'127.0.0.1:{server.server_port}'
            repo = host + '/' + HUB

            def planner(client, *args):
                return [client.manifest(repo + '@' + key) for key in keys]

            def scan():
                client = rebuild.RetentionClient(host=f'reg={host},tls=disabled')
                return rebuild.plan_hub(client, repo, {}, {}, NOW, None, self.cache)

            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with mock.patch.object(rebuild, 'plan_registry', side_effect=planner), \
                        mock.patch.dict(os.environ, REGCTL_CONFIG=str(self.cache.with_name('regctl.json')),
                                        REGCTL='regctl', NO_PROXY='127.0.0.1'):
                    with self.assertRaisesRegex(rebuild.QuotaDeferred, '20 pulls'):
                        scan()
                    self.assertEqual(len(json.loads(self.cache.read_text())), 2)
                    Registry.remaining = 100
                    result = scan()
                    self.assertEqual([key for op, key in requests if op == 'GET'], keys)
                    requests.clear()
                    self.assertEqual(scan(), result)
                    self.assertEqual(requests, [('HEAD', ref) for ref in ['latest', *keys, 'latest']])
            finally:
                server.shutdown()
                thread.join()

    def test_partial_429_keeps_only_verified_bytes_and_rechecks_presence(self):
        self.fail_at = 2
        with self.assertRaisesRegex(rebuild.QuotaDeferred, '429'):
            self.scan(5)
        self.assertIn('cache_changed=true', self.outputs.read_text())
        self.assertEqual(json.loads(self.cache.read_text()), {k: self.bodies[k].decode() for k in self.keys[:2]})
        self.fail_at = None
        first = self.scan(5)
        self.assertEqual(self.heads, self.keys[:2])
        self.assertEqual(self.gets, self.keys[:5])
        self.assertEqual(first, self.scan(5))
        self.assertEqual(self.heads[2:], self.keys[:5])
        self.assertEqual(self.gets, self.keys[:5])

    def test_unreported_quota_finishes_legacy_sized_scan_across_runs(self):
        self.headers = 'Content-Type: application/json'
        for expected in (120, 240, 360):
            with self.assertRaisesRegex(rebuild.QuotaDeferred, 'budget'):
                self.scan(370)
            self.assertEqual(len(self.gets), expected)
        self.assertEqual(len(self.scan(370)), 370)
        self.assertEqual(self.gets, self.keys)
        self.scan(370)
        self.assertEqual(self.gets, self.keys)
        self.assertEqual(self.heads[-370:], self.keys)

    def test_protect_reserve_and_reprobe_when_quota_falls(self):
        self.headers = 'RateLimit-Remaining: 20;w=21600'
        with self.assertRaisesRegex(rebuild.QuotaDeferred, 'Reserving'):
            self.scan(3)
        self.assertFalse(self.gets)
        self.headers = 'RateLimit-Remaining: 200;w=21600'
        def concurrent_usage(command, **kwargs):
            if len(self.gets) >= 16:
                self.headers = 'ratelimit-remaining: 9;w=21600'
            return CacheTests.transport(self, command, **kwargs)
        self.transport = concurrent_usage
        with self.assertRaisesRegex(rebuild.QuotaDeferred, '9 pulls'):
            self.scan(30)
        self.assertEqual(self.gets, self.keys[:16])
        self.assertEqual(len(json.loads(self.cache.read_text())), 16)

    def test_corruption_refetches_and_never_caches_forged_bytes(self):
        self.cache.write_text('truncated')
        self.scan(2)
        self.cache.write_text(json.dumps({self.keys[0]: '{}', self.keys[1]: self.bodies[self.keys[1]].decode()}))
        self.scan(2)
        self.assertEqual(self.gets, [*self.keys[:2], self.keys[0]])
        self.bodies[self.keys[2]] = b'{}'
        with self.assertRaisesRegex(ValueError, 'manifest bytes'):
            self.scan(3)
        self.assertNotIn(self.keys[2], json.loads(self.cache.read_text()))

    def test_disk_hits_cannot_mask_drift_auth_failure_or_missing_manifest(self):
        self.scan(1)
        ref = HUB + '@' + self.keys[0]
        client = rebuild.RetentionClient()
        client.cache = rebuild.HubCache(self.cache, HUB)
        with mock.patch.object(sp, 'check_output', return_value=self.keys[1]), \
                self.assertRaisesRegex(ValueError, 'different manifest'):
            client.manifest(ref)
        for code in (401, 403, 429, 503):
            error = sp.CalledProcessError(1, 'regctl', stderr=f'http {code}')
            with mock.patch.object(sp, 'check_output', side_effect=error) as calls, \
                    self.assertRaises(sp.CalledProcessError):
                client.manifest(ref)
            calls.assert_called_once()
        head = sp.CalledProcessError(1, 'regctl', stderr='http 404')
        missing = sp.CalledProcessError(1, 'regctl', stderr=b'http 404 MANIFEST_UNKNOWN')
        with mock.patch.object(sp, 'check_output', side_effect=[head, self.headers, missing]) as calls, \
                self.assertRaises(sp.CalledProcessError) as caught:
            client.manifest(ref)
        self.assertTrue(rebuild.missing(caught.exception))
        self.assertEqual(calls.call_args.args[0][1:3], ['manifest', 'get'])

    def test_non_hub_reads_do_not_consume_or_populate_disk_cache(self):
        self.scan(1)
        client = rebuild.RetentionClient()
        client.cache = rebuild.HubCache(self.cache, HUB)
        with mock.patch.object(sp, 'check_output', side_effect=self.transport):
            for key in self.keys[:2]:
                client.manifest('ghcr.io/' + HUB + '@' + key)
        self.assertEqual(self.gets[1:], self.keys[:2])
        self.assertEqual(set(client.cache.entries), {self.keys[0]})
