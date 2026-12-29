#!/bin/sh
set -eu

tool_root=$(mktemp -d)
trap 'rm -rf "$tool_root"' EXIT
cp build/renovate/package.json build/renovate/package-lock.json "$tool_root/"
node - "$tool_root" <<'JS'
const assert = require('node:assert/strict');
const root = process.argv[2];
const manifest = require(root + '/package.json');
const lock = require(root + '/package-lock.json');
assert.equal(lock.lockfileVersion, 3);
assert.deepEqual(lock.packages[''].dependencies, manifest.dependencies, 'Update the validator lockfile with package.json');
assert.equal(lock.packages['node_modules/renovate'].version, manifest.dependencies.renovate);
for (const [name, pkg] of Object.entries(lock.packages)) {
  if (!name) continue;
  assert.match(pkg.resolved, /^https:\/\/registry\.npmjs\.org\//, name);
  assert.match(pkg.integrity, /^sha512-[A-Za-z0-9+/]{86}==$/, name);
}
JS
export npm_config_engine_strict=true
npm ci --prefix "$tool_root" --ignore-scripts --no-audit --no-fund \
  --fetch-retries=3 --fetch-retry-mintimeout=3000 --fetch-retry-maxtimeout=15000
npm rebuild --prefix "$tool_root" re2
node -e 'require(process.argv[1])' "$tool_root/node_modules/re2"
node "$tool_root/node_modules/renovate/dist/config-validator.js" --no-global --strict .github/renovate.json
node scripts/testing/check-renovate.mjs "$tool_root/node_modules/renovate"
