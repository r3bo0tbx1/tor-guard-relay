#!/usr/bin/env node
import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { execFileSync } from 'node:child_process';
import { createRequire } from 'node:module';

const renovateRoot = process.argv[2];
assert(renovateRoot, 'Usage: node scripts/testing/check-renovate.mjs /path/to/node_modules/renovate');
const root = process.cwd();
const readJson = async file => JSON.parse(await readFile(file, 'utf8'));
const installed = await readJson(path.join(renovateRoot, 'package.json'));
const validatorFile = 'build/renovate/package.json';
const validatorLock = 'build/renovate/package-lock.json';
const manifest = await readJson(validatorFile);
assert.equal(manifest.private, true);
assert.equal(installed.version, manifest.dependencies.renovate, 'Use the exact locked Renovate version');
const load = file => import(pathToFileURL(path.resolve(renovateRoot, 'dist', file)).href);
const { init } = await load('logger/index.js');
await init();
const { getConfig } = await load('config/defaults.js');
const { mergeChildConfig } = await load('config/utils.js');
const { resolveConfigPresets } = await load('config/presets/index.js');
const { applyPackageRules } = await load('util/package-rules/index.js');
const { get } = await load('modules/versioning/index.js');
const { filterVersions } = await load('workers/repository/process/lookup/filter.js');
const { applyVulnerabilityFixFilter } = await load('workers/repository/process/lookup/vulnerability.js');
const { Vulnerabilities } = await load('workers/repository/process/vulnerabilities.js');
const { extractPackageFile } = await load('modules/manager/custom/regex/index.js');
const npm = await load('modules/manager/npm/index.js');
const { determineLockFileDirs } = await load('modules/manager/npm/post-update/index.js');
const { CustomDatasource } = await load('modules/datasource/custom/index.js');
const { extractPackageFile: extractDockerfile } = await load('modules/manager/dockerfile/index.js');
const { getMatchingFiles } = await load('workers/repository/extract/file-match.js');
const { flattenUpdates } = await load('workers/repository/updates/flatten.js');
const { doAutoReplace } = await load('workers/repository/update/branch/auto-replace.js');
const { GlobalConfig } = await load('config/global.js');
const { extractPackageFile: extractActions } = await load('modules/manager/github-actions/extract.js');
const { isScheduledNow, hasValidSchedule } = await load('workers/repository/update/branch/schedule.js');
const requireRenovate = createRequire(path.resolve(renovateRoot, 'package.json'));
const semver = requireRenovate('semver');
const luxonPackage = requireRenovate.resolve('luxon/package.json');
const luxon = await readJson(luxonPackage);
const { Settings } = await import(pathToFileURL(path.resolve(path.dirname(luxonPackage), luxon.exports['.'].import)).href);

const raw = await readJson(path.join(root, '.github/renovate.json'));
const { config: resolved } = await resolveConfigPresets(raw);
const config = mergeChildConfig(getConfig(), resolved);
const versioning = get('gomod');
const lock = await readFile(path.join(root, 'build/lyrebird/go.mod'), 'utf8');
const selected = name => {
  const escaped = name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  return lock.match(new RegExp(`^\\s*${escaped} (v\\S+)`, 'm'))?.[1];
};
const input = (name, current, updateType = 'patch', depType = 'indirect') => ({
  ...config, manager: 'gomod', datasource: 'go', versioning: 'gomod',
  packageFile: 'build/lyrebird/go.mod', depName: name, packageName: name,
  depType, currentValue: current, currentVersion: current, updateType,
});
const evaluate = async (dependency, extraRules = []) => {
  let result = { ...dependency, packageRules: [...config.packageRules, ...extraRules] };
  for (const stage of ['pre-lookup', 'current-version', 'update-type']) {
    result = await applyPackageRules(result, stage);
  }
  return result;
};
const filtered = (dependency, versions) => filterVersions(
  dependency, dependency.currentValue, versions.at(-1),
  versions.map(version => ({ version })), versioning,
).map(release => release.version);

let checks = 0;
function checked(message) { checks++; console.log(`✅ ${message}`); }

GlobalConfig.set({ localDir: root });
const workflow = '.github/workflows/validate.yml';
const extractedActions = await extractActions(await readFile(workflow, 'utf8'), workflow, config);
const nodeDependencies = extractedActions.deps.filter(dep => dep.depName === 'node');
assert.equal(nodeDependencies.length, 1, 'Extract the validator runtime from the actual workflow');
const nodeDependency = await evaluate({ ...config, ...nodeDependencies[0],
  manager: 'github-actions', packageFile: workflow, updateType: 'major' });
assert(semver.satisfies(process.versions.node, installed.engines.node), 'Run with a supported validator runtime');
assert(nodeDependency.allowedVersions, 'Keep a compatibility constraint on the validator runtime');
assert(semver.subset(nodeDependency.allowedVersions, installed.engines.node),
  'Review the Node rule when the pinned validator changes its engines requirement');
const nodeVersions = get(nodeDependencies[0].versioning ?? 'node');
assert(nodeVersions.matches(process.versions.node, nodeDependency.allowedVersions));
assert(!nodeVersions.matches('26.13.0', nodeDependency.allowedVersions),
  'The unsupported Node 26 proposal must not be offered for this validator');
checked('Actual workflow runtime updates stay within the pinned validator engine requirement');
const otherNode = await evaluate({ ...config, ...nodeDependencies[0],
  manager: 'github-actions', packageFile: '.github/workflows/unrelated.yml', updateType: 'major' });
assert.equal(otherNode.allowedVersions, undefined, 'Do not constrain unrelated Node workflows');
checked('Validator runtime restriction does not affect unrelated Node dependencies');

const trackedFiles = execFileSync('git', ['ls-files', '--cached', '--others', '--exclude-standard'],
  { encoding: 'utf8' }).trim().split('\n');
assert(config.enabledManagers.includes('npm'));
assert(!raw.customManagers.some(manager => manager.depNameTemplate === 'renovate'));
assert(getMatchingFiles({ ...config, ...config.npm, manager: 'npm' }, trackedFiles).includes(validatorFile));
const npmFiles = await npm.extractAllPackageFiles(config, [validatorFile]);
const dep = npmFiles[0].deps.find(item => item.depName === 'renovate');
assert.equal(dep.lockedVersion, installed.version);
assert.equal(npmFiles[0].managerData.npmLock, validatorLock);
const validatorInput = { ...config, ...dep, manager: 'npm', packageFile: validatorFile,
  packageName: dep.depName, currentVersion: dep.currentValue };
const validator = await evaluate({ ...validatorInput, updateType: 'patch' });
assert.notEqual(validator.enabled, false);
assert.notEqual(validator.skipArtifactsUpdate, true);
assert.equal(validator.rangeStrategy, 'pin');
const upgrade = { ...validator, newValue: semver.inc(installed.version, 'patch') };
const updatedManifest = npm.updateDependency({ fileContent: await readFile(validatorFile, 'utf8'),
  packageFile: validatorFile, upgrade });
assert.equal(JSON.parse(updatedManifest).dependencies.renovate, upgrade.newValue);
const dirs = determineLockFileDirs({ upgrades: [upgrade],
  updatedPackageFiles: [{ path: validatorFile, contents: updatedManifest }] }, { npm: npmFiles });
assert.deepEqual(dirs.npmLockDirs, [validatorLock]);
checked('The native npm manager updates the exact validator pin and its adjacent lockfile together');
assert.deepEqual(validator.schedule, ['* 0-3 * * 1']);
assert.equal(hasValidSchedule(validator.schedule)[0], true);
assert.equal(validator.updateNotScheduled, true);
assert.equal(validator.rebaseWhen, 'behind-base-branch');
assert.equal(validator.automerge, false);
assert.equal(validator.groupName, config.groupName, 'Keep the existing per-major PR identity');
assert.equal(validator.groupSlug, config.groupSlug);
const originalNow = Settings.now;
try {
  for (const [timestamp, allowed] of [
    ['2026-11-01T23:59:00Z', false], ['2026-11-02T00:00:00Z', true],
    ['2026-11-02T03:59:00Z', true], ['2026-11-02T04:00:00Z', false],
    ['2026-11-03T01:00:00Z', false],
  ]) {
    Settings.now = () => Date.parse(timestamp);
    assert.equal(isScheduledNow(validator), allowed, timestamp);
  }
} finally {
  Settings.now = originalNow;
}
checked('Validator creation window has correct UTC boundaries; open PR updates and review stay enabled');
const validatorAlert = await evaluate({ ...validatorInput, updateType: 'patch', isVulnerabilityAlert: true });
assert.deepEqual(validatorAlert.schedule, ['at any time']);
assert.equal(validatorAlert.prCreation, 'immediate');
assert.equal(validatorAlert.minimumReleaseAge, '0 days');
assert.equal(validatorAlert.automerge, false);
checked('Received validator security alerts bypass routine scheduling and still require review');
const validatorText = await readFile(validatorFile, 'utf8');
for (const [selector, reference] of Object.entries(manifest.overrides?.renovate ?? {})) {
  const name = selector.split('@')[0];
  assert.equal(reference, '$' + name);
  const pin = npmFiles[0].deps.find(item => item.depType === 'dependencies' && item.depName === name);
  assert(pin && !pin.skipReason, `Renovate must track ${name} directly`);
  assert.equal(pin.lockedVersion, manifest.dependencies[name]);
  assert.equal(pin.currentValue, pin.lockedVersion);
  const input = { ...config, ...pin, manager: 'npm', packageFile: validatorFile,
    packageName: name, currentVersion: pin.currentValue, updateType: 'patch' };
  const routine = await evaluate(input);
  assert.notEqual(routine.enabled, false);
  assert.notEqual(routine.skipArtifactsUpdate, true);
  assert.equal(routine.rangeStrategy, 'pin');
  assert.equal(routine.groupSlug, 'renovate-validator-dependencies');
  assert.deepEqual(routine.schedule, validator.schedule);
  assert.equal(routine.updateNotScheduled, true);
  assert.equal(routine.automerge, false);
  const major = await evaluate({ ...input, updateType: 'major' });
  assert.notEqual(major.groupSlug, routine.groupSlug);
  assert.equal(major.automerge, false);
  const alert = await evaluate({ ...input, isVulnerabilityAlert: true });
  assert.deepEqual(alert.schedule, ['at any time']);
  assert.equal(alert.groupName, null);
  assert.equal(alert.prCreation, 'immediate');
  assert.equal(alert.automerge, false);
  const upgrade = { ...routine, newValue: semver.inc(pin.currentValue, 'patch') };
  const contents = npm.updateDependency({ fileContent: validatorText, packageFile: validatorFile, upgrade });
  assert.deepEqual(JSON.parse(contents), { ...manifest,
    dependencies: { ...manifest.dependencies, [name]: upgrade.newValue } });
  const dirs = determineLockFileDirs({ upgrades: [upgrade],
    updatedPackageFiles: [{ path: validatorFile, contents }] }, { npm: npmFiles });
  assert.deepEqual(dirs.npmLockDirs, [validatorLock]);
}
checked('Validator pins update with the lockfile, with separate review for majors and security alerts');
for (const dep of [
  { ...config, manager: 'custom.regex', packageFile: 'build/security-tools.json',
    datasource: 'go', depName: 'golang.org/x/vuln', packageName: 'golang.org/x/vuln' },
  { ...config, manager: 'dockerfile', datasource: 'docker', depName: 'alpine', packageName: 'alpine' },
]) {
  const result = await evaluate({ ...dep, updateType: 'patch' });
  assert.deepEqual(result.schedule, ['at any time']);
}
checked('Go security tooling and Alpine updates retain their existing immediate eligibility');

const alpineInput = {
  ...config, datasource: 'docker', depName: 'alpine', packageName: 'alpine', updateType: 'patch',
};
for (const packageFile of ['Dockerfile', 'Dockerfile.edge']) {
  const rule = await evaluate({ ...alpineInput, manager: 'dockerfile', packageFile });
  assert.equal(rule.pinDigests === true, packageFile === 'Dockerfile', packageFile);
}
for (const packageFile of ['CHANGELOG.md', 'docs/releases/v2.2.0.md', 'README.md']) {
  const rule = await evaluate({ ...alpineInput, manager: 'custom.regex', packageFile });
  assert.equal(rule.enabled !== false, packageFile === 'README.md', packageFile);
}
checked('Stable Alpine pins include the digest and the package rules exclude published history');

const boundaries = [
  ['github.com/pion/webrtc/v4', 'v4.2.20', 'v4.2.23'],
  ['github.com/pion/ice/v4', 'v4.4.2', 'v4.4.7'],
  ['github.com/pion/turn/v5', 'v5.1.0', 'v5.1.2'],
  ['github.com/pion/mdns/v2', 'v2.2.0', 'v2.2.2'],
  ['github.com/pion/srtp/v3', 'v3.0.13', 'v3.1.3'],
];
for (const [name, current, incompatible] of boundaries) {
  const dependency = await evaluate(input(name, current));
  assert.equal(selected(name), current, `${name}: reassess compatibility rules when the lock changes`);
  assert.notEqual(dependency.enabled, false, `${name}: keep version lookups enabled`);
  assert(versioning.matches(current, dependency.allowedVersions), `${name}: selected version exceeds limit`);
  assert.deepEqual(filtered(dependency, [current, incompatible]), [], name);
  checked(`${name}: reviewed version allowed; migration proposal filtered`);
}

const net = await evaluate(input('golang.org/x/net', 'v0.60.0', 'minor', 'require'));
assert.deepEqual(filtered(net, ['v0.60.0', 'v0.61.0']), ['v0.61.0']);
assert.equal(net.groupSlug, 'lyrebird-go-dependencies');
assert.equal(net.automerge, false);
checked('Compatible direct Go updates remain grouped and eligible');

const rtcp = await evaluate(input('github.com/pion/rtcp', 'v1.2.18'));
assert.equal(rtcp.groupSlug, net.groupSlug);
assert.notEqual(rtcp.enabled, false);
checked('Compatible indirect patch updates share the same group');

const rtp = await evaluate(input('github.com/pion/rtp', 'v1.10.5', 'major'));
assert.equal(rtp.enabled, false);
checked('Ordinary indirect major import-path migration is deferred');
const directMajor = await evaluate(input('example.com/direct', 'v1.0.0', 'major', 'require'));
assert.notEqual(directMajor.enabled, false);
checked('Direct major updates are still available for separate review');

const osv = new Vulnerabilities(undefined);
for (const [name, current, fixed] of [
  boundaries[0], ['github.com/pion/rtp', 'v1.10.5', 'v2.0.0'],
]) {
  const advisory = osv.vulnerabilityToPackageRules({
    vulnerability: { id: 'TEST-SECURITY-FIX', summary: 'Synthetic policy fixture', severity: [] },
    affected: { package: { ecosystem: 'Go', name }, ranges: [] },
    packageName: name, depType: 'indirect', depVersion: current,
    fixedVersion: `>=${fixed}`, datasource: 'go', packageFileConfig: config,
  });
  assert(advisory);
  const result = await evaluate(input(name, current, 'major'), [advisory]);
  assert.notEqual(result.enabled, false, name);
  assert.deepEqual(filtered(result, [current, fixed]), [fixed], 'Keep OSV fix range; remove routine ceiling');
  assert.equal(result.groupName, null);
  assert.equal(result.groupSlug, null);
  assert.equal(result.prCreation, 'immediate');
  assert.equal(result.automerge, false);
  checked(`${name}: OSV fix crosses routine restrictions and requires review`);
}

for (const [name, current, fixed] of [
  boundaries[0], ['github.com/pion/rtp', 'v1.10.5', 'v2.0.0'],
]) {
  const advisory = {
    matchDatasources: ['go'], matchPackageNames: [name], matchCurrentVersion: `<${fixed}`,
    vulnerabilityFixVersion: fixed, isVulnerabilityAlert: true,
    force: { ...config.vulnerabilityAlerts },
  };
  const result = await evaluate(input(name, current, 'major'), [advisory]);
  assert.notEqual(result.enabled, false);
  const releases = filtered(result, [current, fixed]).map(version => ({ version }));
  const security = applyVulnerabilityFixFilter(result, {}, versioning, releases);
  assert.deepEqual(security.releases.map(release => release.version), [fixed]);
  assert.equal(result.prCreation, 'immediate');
  assert.equal(result.groupName, null);
  assert.equal(result.groupSlug, null);
  assert.equal(result.automerge, false);
  checked(`${name}: GitHub fix crosses routine restrictions and retains its fix filter`);
}

const source = await applyPackageRules({ ...config, manager: 'custom.regex', datasource: 'git-refs',
  depName: 'Lyrebird source', packageName: raw.customManagers[0].packageNameTemplate }, 'pre-lookup');
assert.notEqual(source.enabled, false);
assert.equal(source.groupName, '🧅 Lyrebird source pin');
assert.equal(source.automerge, false);
checked('Upstream source monitoring remains independent and enabled');
assert.equal(config.osvVulnerabilityAlerts, true);
assert.equal(config.vulnerabilityAlerts.enabled, true);
assert.equal(config.commitMessageAction, 'update');
assert(!config.postUpdateOptions.includes('gomodTidy'), 'Do not tidy the source-less lock directory');
checked('Security monitoring, lowercase summaries and source-aware lock maintenance retained');

const alpineManagers = raw.customManagers.filter(manager => manager.depNameTemplate === 'alpine');
assert.equal(alpineManagers.length, 2, 'Track current Alpine references and the OCI label separately');
const dockerfile = await readFile('Dockerfile', 'utf8');
const alpineVersion = dockerfile.match(/^FROM alpine:(\d+\.\d+\.\d+)/m)[1];
const nextAlpine = alpineVersion.replace(/\d+$/, patch => Number(patch) + 1);
const covered = new Set();
const scratch = await mkdtemp(path.join(tmpdir(), 'relay-renovate-'));
GlobalConfig.set({ localDir: scratch });
try {
  const { tgzUtils } = requireRenovate('@yarnpkg/core');
  const { xfs, npath } = requireRenovate('@yarnpkg/fslib');
  const cache = requireRenovate('cacache');
  const archive = path.join(scratch, 'sample.tgz');
  const target = await mkdtemp(path.join(scratch, 'extracted-'));
  await writeFile(path.join(scratch, 'sample.txt'), 'relay fixture');
  await requireRenovate('tar').create({ cwd: scratch, gzip: true, file: archive }, ['sample.txt']);
  await tgzUtils.extractArchiveTo(await readFile(archive), xfs, { prefixPath: npath.toPortablePath(target) });
  assert.equal(await readFile(path.join(target, 'sample.txt'), 'utf8'), 'relay fixture');
  const cacheDir = path.join(scratch, 'cache');
  await cache.put(cacheDir, 'sample', 'relay fixture');
  assert.equal((await cache.get(cacheDir, 'sample')).data.toString(), 'relay fixture');
  await cache.verify(cacheDir);
  checked('Yarn extracts a real archive and the validator cache round-trips its contents');

  const registryFile = 'build/registry-tools.json';
  const registryText = await readFile(registryFile, 'utf8');
  const pin = JSON.parse(registryText);
  const manager = raw.customManagers.find(m => m.depNameTemplate === 'regclient/regclient');
  assert.deepEqual(getMatchingFiles(manager, trackedFiles), [registryFile]);
  const registry = extractPackageFile(registryText, registryFile, manager);
  assert.equal(registry.deps.length, 1);
  const [regctl] = registry.deps;
  assert.equal(regctl.currentValue, pin.regctl);
  assert.equal(regctl.currentDigest, pin['linux-amd64-sha256']);
  const next = 'v' + semver.inc(pin.regctl, 'patch');
  const hash = 'b'.repeat(64);
  const asset = { name: 'regctl-linux-amd64', state: 'uploaded', digest: 'sha256:' + hash };
  const release = { tag_name: next, draft: false, prerelease: false, published_at: '2026-01-01T00:00:00Z' };
  await writeFile(path.join(scratch, 'releases.json'), JSON.stringify([
    { ...release, assets: [{ ...asset, name: 'regctl-linux-arm64' }, asset] },
    { ...release, draft: true, assets: [asset] },
    { ...release, prerelease: true, assets: [asset] },
    { ...release, assets: [{ ...asset, name: 'regctl-linux-arm64' }] },
    { ...release, assets: [{ ...asset, digest: null }] },
    { ...release, assets: [{ ...asset, digest: 'sha256:bad' }] },
  ]));
  const result = await new CustomDatasource().getReleases({
    ...regctl, customDatasources: config.customDatasources, registryUrl: 'file://releases.json',
  });
  assert.equal(result.releases.length, 1);
  const [candidate] = result.releases;
  assert.equal(candidate.newDigest, hash);
  const regctlChanges = newDigest => flattenUpdates({ ...config, semanticCommits: 'disabled' }, {
    regex: [{ ...manager, packageFile: registryFile, deps: [{ ...regctl,
      updates: [{ updateType: 'patch', newValue: candidate.version, newDigest }] }] }],
  });
  for (const stale of [undefined, null, regctl.currentDigest]) {
    assert.equal((await regctlChanges(stale)).length, 0);
  }
  const [update] = await regctlChanges(candidate.newDigest);
  assert.equal(update.automerge, false);
  const replaced = await doAutoReplace(update, registryText, false);
  assert.deepEqual(JSON.parse(replaced), { ...pin, regctl: next, 'linux-amd64-sha256': hash });
  checked('regctl updates pair a stable release with its Linux AMD64 asset checksum');

  const dockerDeps = extractDockerfile(dockerfile, 'Dockerfile', config.dockerfile).deps;
  const stages = dockerDeps.filter(dep => dep.depName === 'alpine');
  assert.deepEqual(stages.map(dep => dep.depType), ['stage', 'final']);
  assert.match(stages[0].currentDigest, /^sha256:[a-f0-9]{64}$/);
  const changes = update => flattenUpdates({ ...config, semanticCommits: 'disabled' }, {
    dockerfile: [{ packageFile: 'Dockerfile', deps: dockerDeps.map(dep => ({
      ...dep, updates: dep.depName === 'alpine' ? [update] : [],
    })) }],
  });
  for (const newDigest of [undefined, null, stages[0].currentDigest]) {
    assert.equal((await changes({ updateType: 'patch', newValue: nextAlpine, newDigest })).length, 0);
  }
  const fresh = 'sha256:' + 'a'.repeat(64);
  for (const [updateType, newValue] of [['patch', nextAlpine], ['digest', alpineVersion]]) {
    let updated = dockerfile;
    const replacements = await changes({ updateType, newValue, newDigest: fresh });
    assert.equal(replacements.length, 2);
    for (const rule of replacements) {
      assert.equal(rule.groupName, '🐳 Alpine Base Image');
      updated = await doAutoReplace(rule, updated, false);
      assert.equal(typeof updated, 'string');
    }
    assert.equal(updated, dockerfile.replaceAll(stages[0].replaceString, `alpine:${newValue}@${fresh}`));
    checked(`Alpine ${updateType} replacement updates both stable FROM pins together`);
  }
  const targets = alpineManagers.map(manager => new Set(getMatchingFiles(
    { ...manager, manager: 'regex' }, trackedFiles)));
  assert.equal(targets.filter(files => files.has('Dockerfile')).length, 1,
    'Only the OCI label manager may touch the stable Dockerfile');
  assert(!targets.some(files => files.has('Dockerfile.edge')));
  for (const file of new Set(trackedFiles)) {
    if (!/\.(?:md|sh|ya?ml|json)$/.test(file) && file !== 'Dockerfile') continue;
    const text = await readFile(file, 'utf8');
    const history = file === 'CHANGELOG.md' || file.startsWith('docs/releases/');
    for (const [index, manager] of alpineManagers.entries()) {
      if (!targets[index].has(file)) continue;
      const extracted = extractPackageFile(text, file, manager);
      if (!extracted) continue;
      let updated = text;
      for (const [depIndex, dep] of extracted.deps.entries()) {
        const rule = await applyPackageRules({ ...config, manager: 'custom.regex', ...dep,
          packageName: dep.packageName ?? dep.depName,
          packageFile: file, updateType: 'patch' }, 'update-type');
        if (history) {
          assert.equal(rule.enabled, false, `${file}: historical facts must not be proposed for update`);
          continue;
        }
        assert.notEqual(rule.enabled, false);
        assert.equal(dep.currentValue, alpineVersion, `${file}: current Alpine reference drifted`);
        assert.equal(rule.groupName, '🐳 Alpine Base Image');
        assert.equal(rule.groupSingleUpdates, true);
        assert.equal(rule.automerge, false);
        updated = await doAutoReplace({ ...config, ...manager, ...extracted, ...dep,
          manager: 'regex', packageFile: file, depIndex, newValue: nextAlpine }, updated, false);
        assert.equal(typeof updated, 'string', `${file}: Renovate must produce a real replacement`);
      }
      if (history) continue;
      const after = extractPackageFile(updated, file, manager);
      assert.equal(after.deps.length, extracted.deps.length, `${file}: preserve every reference`);
      assert(after.deps.every(dep => dep.currentValue === nextAlpine), `${file}: update every occurrence`);
      if (file === 'Dockerfile') {
        assert.equal(updated.match(/^FROM alpine:.*$/m)[0], text.match(/^FROM alpine:.*$/m)[0],
          'The custom manager updates only metadata; the Dockerfile manager owns FROM and its digest');
      }
      covered.add(file);
    }
    if (!history && /(?:alpine:|Alpine(?: Linux)? )\d+\.\d+\.\d+/.test(text)) {
      assert(covered.has(file), `${file}: no Renovate manager covers this current Alpine reference`);
    }
  }
} finally {
  await rm(scratch, { recursive: true, force: true });
}
assert(covered.has('README.md') && covered.has('SECURITY.md') && covered.has('Dockerfile'));
checked(`Alpine base metadata and ${covered.size - 1} current files share reviewed, working replacements`);
checked('Alpine automation preserves historical release notes and changelog records');
console.log(`🧅 ${checks} Renovate behavior checks passed with ${installed.version}`);
