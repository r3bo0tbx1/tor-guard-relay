"""Exercise the reviewed exception, official recovery and source evidence."""
import hashlib
import importlib.util
import io
import os
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load(path):
    spec = importlib.util.spec_from_file_location(Path(path).stem, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


source = load('build/busybox/source.py')
image = load('scripts/testing/check-image.py')
probe = load('scripts/testing/check-busybox.py')


def database(version):
    return ''.join(f'P:{name}\nV:{version}\n\n' for name in source.PACKAGES)


class BusyBoxTests(unittest.TestCase):
    def test_official_wins_even_if_old_revision_is_approved(self):
        for revision in (source.MINIMUM, '1.38.0-r100', '1.39.0-r0'):
            for arch in ('x86_64', 'aarch64'):
                self.assertIsNone(source.select(source.lock(), arch, source.packages(database(revision))))

    def test_review_only_applies_to_exact_revision_and_architecture(self):
        lock = dict(source.lock(), approved_from={'aarch64': ['1.38.0-r9']})
        stale = source.packages(database('1.38.0-r9'))
        self.assertEqual(source.select(lock, 'aarch64', stale), '1.38.0-r9')
        with self.assertRaises(ValueError):
            source.select(lock, 'x86_64', stale)
        for packages in ({}, dict(stale, ssl_client=source.MINIMUM), source.packages(database('1.38.0-r11'))):
            with self.assertRaises(ValueError):
                source.select(lock, 'aarch64', packages)

    def test_invalid_lock_blocks_before_fetch(self):
        for change in (dict(version='1.38.0-r9'), dict(aports_commit='main'), dict(source_sha256='1234'),
                       dict(approved_from={'aarch64': ['1.38.0-r13']}),
                       dict(approved_from={'aarch64': ['1.37.0-r9']})):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / 'source.json').write_text(json.dumps(dict(source.lock(), **change)))
                with mock.patch.object(source, 'ROOT', Path(tmp)), self.assertRaises(ValueError):
                    source.lock()

    def test_bad_download_cannot_be_used_for_a_build(self):
        for content in (b'', b'changed archive'):
            with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
                    source.urllib.request, 'urlopen', return_value=io.BytesIO(content)):
                with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
                    source.fetch(source.lock(), Path(tmp))
                self.assertFalse(list(Path(tmp).iterdir()))

    def test_final_runtime_must_pass_even_for_approved_architecture(self):
        with self.assertRaisesRegex(ValueError, 'below minimum'):
            image.check_busybox(database('1.38.0-r9'), 'arm64', '', '')
        with self.assertRaises(ValueError):
            image.check_busybox(database('1.38.0-r12'), 'arm64', '', '')
        self.assertEqual(image.check_busybox(database(source.MINIMUM), 'amd64', '', '')['provider'], 'alpine')

    def test_verify_corresponding_source_and_scripts(self):
        lock = dict(source.lock(), approved_from={'aarch64': ['1.38.0-r9']})
        db = database(lock['version'])
        world = '\n'.join(name + '><Q1abc' for name in source.PACKAGES)
        with self.assertRaisesRegex(ValueError, 'missing corresponding source'):
            image.check_busybox(db, 'arm64', '', world)
        manifest = [lock['recipe_sha256'] + '  aports.tar.gz',
                    lock['source_sha256'] + '  busybox-' + lock['version'].split('-')[0] + '.tar.bz2']
        for filename in ('source.py', 'build.sh', 'install.sh', 'source.json'):
            digest = hashlib.sha256((source.ROOT / filename).read_bytes()).hexdigest()
            manifest.append(digest + '  ' + filename)
        with mock.patch.object(image.busybox, 'lock', return_value=lock):
            evidence = image.check_busybox(db, 'arm64', '\n'.join(manifest), world)
            self.assertEqual(evidence['aports_commit'], lock['aports_commit'])
            with self.assertRaises(ValueError):
                image.check_busybox(db, 'arm64', '\n'.join(manifest[1:]), world)
            with self.assertRaises(ValueError):
                image.check_busybox(db, 'amd64', '\n'.join(manifest), world)

    def test_both_variants_keep_offline_build_and_matching_policy(self):
        for name in ('Dockerfile', 'Dockerfile.edge'):
            text = (ROOT / name).read_text()
            self.assertIn('RUN --network=none sh /build/busybox/build.sh', text)
            self.assertIn('sh /tmp/install-busybox.sh', text)
            self.assertNotIn('--allow-untrusted', text)
            probe.probe(text, 'arm64', watch=True)
            with self.assertRaises(ValueError):
                probe.probe(text.replace(source.MINIMUM, '1.38.0-r0'), 'arm64', watch=True)

    def test_watch_distinguishes_partial_recovery_retirement_and_new_patches(self):
        for versions, retire, newer in (
            (['1.38.0-r9', source.MINIMUM], False, False),
            ([source.MINIMUM, source.MINIMUM], True, False),
            ([source.MINIMUM, '1.39.0-r0'], True, True),
        ):
            def export(args, **kwargs):
                dest = next(arg for arg in args if arg.startswith('--output=type=local,dest='))
                (Path(dest.split('dest=')[1]) / 'installed').write_text(database(versions.pop(0)))
                return mock.Mock(returncode=0)

            lock = dict(source.lock(), approved_from={'aarch64': ['1.38.0-r9']})
            with tempfile.TemporaryDirectory() as directory:
                summary = Path(directory) / 'summary'
                with mock.patch.dict(os.environ, {'DOCKER': 'docker', 'GITHUB_STEP_SUMMARY': str(summary)}), \
                        mock.patch('sys.argv', ['check-busybox.py', '--watch']), \
                        mock.patch.object(probe.source, 'lock', return_value=lock), \
                        mock.patch.object(probe.subprocess, 'run', side_effect=export):
                    probe.main()
                self.assertEqual('retire' in summary.read_text(), retire)
                self.assertEqual('newer BusyBox' in summary.read_text(), newer)
