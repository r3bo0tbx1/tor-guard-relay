"""Cache immutable Docker Hub manifest bytes. Registry state is always live."""
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

MAX_CACHE = 32 * 1024 * 1024
MAX_BODY = 1024 * 1024
RESERVE = 20
UNKNOWN_BUDGET = 120


def remaining_pulls(client, repository):
    headers = client.run('manifest', 'head', repository + ':latest', '--format', 'raw-headers')
    values = re.findall(r'(?im)^ratelimit-remaining:[ \t]*(\d+)\b', headers)
    return min(map(int, values), default=None)


class QuotaDeferred(Exception):
    """Planning must stop before publishing a plan or recording deletion intent."""


def output(name, value):
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as stream:
            stream.write(f'{name}={value}\n')


def report(message):
    print(message, flush=True)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as stream:
            stream.write(f'\n{message}\n')


class HubCache:
    def __init__(self, path, repository):
        self.path = path
        self.repository = repository
        self.entries = {}
        self.hits = self.downloads = 0
        self.remaining = None
        self.next_probe = 0
        if path.is_symlink():
            raise ValueError('Manifest cache cannot be a symlink')
        if path.is_file() and path.stat().st_size <= MAX_CACHE:
            try:
                data = json.loads(path.read_bytes())
                if isinstance(data, dict):
                    for digest, text in data.items():
                        if not isinstance(text, str):
                            continue
                        raw = text.encode('utf-8')
                        if len(raw) <= MAX_BODY and 'sha256:' + hashlib.sha256(raw).hexdigest() == digest:
                            self.entries[digest] = raw
            except (ValueError, RecursionError):
                self.entries.clear()
        self.initial = set(self.entries)

    def probe(self, client):
        remaining = remaining_pulls(client, self.repository)
        if remaining is not None:
            self.remaining = remaining
        if self.remaining is not None and self.remaining <= RESERVE:
            raise QuotaDeferred(f'Docker Hub reports {self.remaining} pulls remaining. Reserving {RESERVE}.')
        self.next_probe = self.downloads + 16

    def before_get(self, client):
        if self.downloads >= self.next_probe or (self.remaining is not None and self.remaining <= RESERVE):
            self.probe(client)
        if self.remaining is None and self.downloads >= UNKNOWN_BUDGET:
            raise QuotaDeferred(f'No quota header. Reached the {UNKNOWN_BUDGET}-manifest planning budget.')

    def remember(self, digest, raw):
        self.downloads += 1
        if self.remaining is not None:
            self.remaining -= 1
        if len(raw) <= MAX_BODY:
            self.entries[digest] = raw

    def finish(self):
        remaining = self.remaining if self.remaining is not None else 'unreported'
        report(f'Docker Hub manifest planning · {self.hits} verified disk hits · '
               f'{self.downloads} downloads · remaining pull estimate {remaining}')
        if set(self.entries) == self.initial:
            return
        encoded = json.dumps({key: body.decode('utf-8') for key, body in self.entries.items()},
                             separators=(',', ':'), ensure_ascii=False).encode('utf-8')
        if len(encoded) > MAX_CACHE:
            raise ValueError('Manifest cache exceeds safety limit')
        with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as stream:
            stream.write(encoded)
        Path(stream.name).replace(self.path)
        output('cache_changed', 'true')
