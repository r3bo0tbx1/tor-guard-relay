"""Copy an unapplied retention batch into independent OCI layouts and rehearse offline recovery."""
import argparse
import json
from pathlib import Path
import re
import tempfile

from registry_tools import Client, sha256

DIGEST = re.compile('sha256:[0-9a-f]{64}')
REF_NAME = 'org.opencontainers.image.ref.name'
OCI_INDEX = 'application/vnd.oci.image.index.v1+json'
ATTESTATION = 'application/vnd.docker.attestation.manifest.v1+json'


def verify(layout, root, tag='backup'):
    if not DIGEST.fullmatch(root):
        raise ValueError('Invalid root digest')
    entries = json.loads((layout / 'index.json').read_text())['manifests']
    by_tag = {entry.get('annotations', {}).get(REF_NAME): entry for entry in entries}
    if len(by_tag) != len(entries) or tag not in by_tag or by_tag[tag]['digest'] != root:
        raise ValueError('OCI root changed')
    primary = by_tag.pop(tag)
    checked = {}

    def blob(item):
        digest = item['digest']
        if not DIGEST.fullmatch(digest):
            raise ValueError('Invalid OCI descriptor')
        path = layout / 'blobs' / 'sha256' / digest[7:]
        if path.stat().st_size != item['size'] or sha256(path) != digest[7:]:
            raise ValueError('Corrupt OCI content')
        return path

    def visit(item):
        doc = json.loads(blob(item).read_bytes())
        checked[item['digest']] = doc
        if 'manifests' in doc:
            for child in doc['manifests']:
                visit(child)
        else:
            blob(doc['config'])
            for layer in doc['layers']:
                blob(layer)

    visit(primary)
    for name, index in by_tag.items():
        if not isinstance(name, str) or not re.fullmatch('sha256-[0-9a-f]{64}', name):
            raise ValueError('Unexpected OCI reference')
        subject = 'sha256:' + name[7:]
        if subject not in checked or index['mediaType'] != OCI_INDEX:
            raise ValueError('Unrelated OCI referrer index')
        doc = json.loads(blob(index).read_bytes())
        refs = doc.get('manifests')
        if (doc.get('mediaType') != OCI_INDEX or doc.get('schemaVersion') != 2
                or not refs or len({ref['digest'] for ref in refs}) != len(refs)):
            raise ValueError('Invalid OCI referrer index')
        for ref in refs:
            attestation = checked.get(ref['digest'], {})
            target = attestation.get('subject', {})
            if (ref.get('artifactType') != ATTESTATION or attestation.get('artifactType') != ATTESTATION
                    or ref['mediaType'] != attestation['mediaType'] or target.get('digest') != subject
                    or target['mediaType'] != checked[subject]['mediaType']):
                raise ValueError('Unexpected OCI attestation')
            blob(ref)
            blob(target)
    return set(checked)


def rehearse(client, source, destination, root):
    client.run('image', 'copy', '--force-recursive', source, destination)
    if client.run('image', 'digest', destination) != root:
        raise ValueError('Recovered digest differs from the retention plan')


def recover(plan, directory, owner, *, offline=False):
    if (plan.get('completed') is not False or plan.get('interrupted') or 'cleanup_deployment_id' in plan
            or any(row.get('applied') or row.get('attempts') for row in plan['registries'])):
        raise ValueError('An unapplied preview is required')
    if not re.fullmatch('[a-z0-9-]+', owner):
        raise ValueError('Invalid owner')
    hub = owner + '/onion-relay'
    reports = plan['registries']
    if len(reports) != 2 or {row['registry'] for row in reports} != {hub, 'ghcr.io/' + hub}:
        raise ValueError('Expected both trusted repositories')
    if not offline:
        directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    client = Client()
    completed = []
    for report in reports:
        registry = report['registry']
        targets = set(report['manifest_targets']) | {row['digest'] for row in report['package_targets']}
        covered = set()
        for root in report['batch_roots']:
            if not DIGEST.fullmatch(root) or root not in targets:
                raise ValueError('Unexpected batch root')
            layout = directory / (('hub-' if registry == hub else 'ghcr-') + root[7:])
            ref = f'ocidir://{layout.resolve()}:backup'
            if not offline:
                rehearse(client, registry + '@' + root, ref, root)
            covered.update(verify(layout, root))
            with tempfile.TemporaryDirectory() as tmp:
                restored = Path(tmp) / 'restored'
                rehearse(client, ref, f'ocidir://{restored}:restored', root)
                verify(restored, root, 'restored')
            completed.append({'registry': registry, 'digest': root, 'layout': layout.name})
        if not targets <= covered:
            raise ValueError('Incomplete recovery coverage')
    return {'plan_sha256': plan['plan_sha256'], 'restored': completed}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--preview', type=Path, required=True)
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--owner', default='r3bo0tbx1')
    parser.add_argument('--offline', action='store_true')
    args = parser.parse_args()
    receipt = recover(json.loads(args.preview.read_text()), args.directory, args.owner, offline=args.offline)
    print(json.dumps(receipt, indent=2))


if __name__ == '__main__':
    main()
