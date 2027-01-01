# Release Automation Scripts

This directory contains automation scripts for managing releases, version updates, and release notes generation.

## 🔐 Verified image identities

Docker's classic image store reports a configuration digest as the inspected image ID. Its containerd image store can report the image manifest digest instead. Promotion binds either representation to the exact imported archive, then checks the imported configuration's architecture, OS, version and source revision. A checksum or identity mismatch still blocks publication before registry uploads.

Publication evidence stores canonical configuration digests in `image_ids` and preserves Docker's reported IDs in `inspected_image_ids`. Original-release retention accepts configuration, manifest and index IDs while protecting their parent indexes and architecture children. The immutable Git release tag and original release evidence remain unchanged when a reviewed main rebuild refreshes image tags.

## Overview

The release automation includes three main components:

1. **Auto-generate release notes** from conventional commits
2. **Auto-update version** numbers across all documentation
3. **SBOM generation** (CycloneDX & SPDX) integrated into CI/CD

## Scripts

## 🛠️ Local commands

The original [v2.2.1 release](../../docs/releases/v2.2.1.md) shipped Tor 0.4.9.15. Current source builds use the reviewed pin for a rebuild of the same project version. See the [source update and migration guidance](../../docs/MIGRATION.md#-reviewed-tor-source-updates). [build/tor/source.json](../../build/tor/source.json) is the version/checksum/signer pin and current acceptance floor; the pin checker rejects build-path or base drift. Current policy also applies to explicit older-tag rebuilds. A source-only pass never authorizes publication.

```sh
sh scripts/release/update-version.sh 2.2.1 --dry-run
python3 scripts/release/check-versions.py
python3 scripts/release/check-versions.py --print-version
python3 scripts/testing/check-dependency-pins.py
python3 scripts/release/update-tor-source.py --output /tmp/tor-upstream.json
python3 scripts/testing/check-docs.py
python3 scripts/release/render-release-notes.py --root . --version 2.2.1 --output /tmp/v2.2.1-release-notes.md
sh scripts/release/generate-release-notes.sh 2.2.1 v2.2.0 --output /tmp/release-draft.md
```

The version checker discovers tracked and nonignored documentation, scripts and workflows, synchronizing current Alpine references from the stable Dockerfile. `--write` applies changes; `--version X.Y.Z` also updates managed current project references. `RELAY_VERSION` markers include the project version's `v` prefix; `RELAY_IMAGE_VERSION` markers keep image tags without that prefix, including the Docker Hub tag table. Published release notes and changelog dependency records retain their original versions. Historical migration release semantics are retained.

The notes generator handles leading gitmoji, conventional scopes and multiline breaking-change bodies, and keeps emoji headings by default. Use `--no-emoji` or `--format plain` only when you want plain output. Its output is a review draft. The release workflow publishes the curated file at `docs/releases/vVERSION.md`.

The upstream checker discovers stable releases directly from Tor and authenticates any newer archive. On main, the proposal job checks all eight published-image assessments and maintains a draft PR that updates the source lock. Missing assets, invalid signatures, unknown signers and checksum failures block the proposal. Use `--version VERSION --write` for a verified local pin. Compatible Tor updates can refresh existing 2.2.1 image tags through reviewed main rebuilds. [Tor source maintenance](../../build/tor/README.md)

After reviewing upstream changes, the owner can authorize a squash merge with **👍 on the Tor PR description**. The scheduled 👤🎟️ check looks for that approval every 15 minutes and requests a fresh 🔒🧅 run once the required checks pass. A new revision requires a new reaction. [Automatic update PR](../../build/tor/README.md#-automatic-update-pr)

For an exact manual request, use **Actions → 🔒🧅 → Run workflow → tor_version**. The workflow authenticates that release and rejects requests below the reviewed pin or the highest installed version across this run's published images. A verified equal version passes. A verified newer version on main follows the draft PR path. [Manual source-check procedure](../../build/tor/README.md#-check-an-exact-release-manually)


### 📝 Curated notes and version markers

For registry cleanup, `review-fleet-protection.py` prepares a separate additive policy proposal from fresh inventories of distinct Docker engines. It preserves existing rollback identities and automatic-retention settings, and never renews a review from stale reports. See the [fleet-review procedure](../../docs/REGISTRY-RETENTION.md#-prepare-a-fleet-review-proposal) before confirming complete coverage.

Use the notes generator for a local review draft; the hosted release publishes `docs/releases/vVERSION.md`. The version synchronizer updates explicit current markers and validates examples against the stable Dockerfile, leaving historical changelog entries intact. No helper commits, pushes, signs or publishes automatically.

`render-release-notes.py` validates local files and Markdown heading anchors against the selected source, even before its Git tag exists. It converts relative, GitHub root-relative and `main` documentation links to absolute `vVERSION` links, and uses raw tagged content for images. Explicit links to another source ref fail instead of drifting to the wrong documentation. External references, release-body anchors and fenced examples remain unchanged. The PR gate checks the rendered notes; the release pipeline checks them before building candidates and again before publishing the body. The publishing helper comes from the reviewed policy worktree. These offline checks do not claim that external websites or an unpublished release page are already available.

---

## CI/CD Integration

## 🏗️ Candidate pipeline

1. Resolve the triggering release tag or the immutable main commit for a merged Tor upgrade, manual rebuild or scheduled rebuild. An explicit manual `source_tag` selects the original release source. Require source and release-version ancestry on main. Resolve the current reviewed main security-policy SHA separately.
2. Build stable and edge candidates for AMD64 and ARM64, without publishing.
3. Run offline behavior tests and component security floors against each loaded image.
4. Analyze Go source reachability with the selected source/lock/toolchain, proving that the transport matches the candidate byte for byte. Generate SBOMs and run blocking vulnerability/secret scans. Use current main security policy and component floors even when rebuilding an older tag.
5. Save each validated image, checksum, inspect metadata and scan evidence.
6. Verify those same archives and their config identities, import them into a temporary OCI layout, publish architecture manifests by digest, and assemble version/alias manifests from those digests. No public architecture staging tags are created.
7. For a release tag push, publish curated release notes and attach security evidence after promotion succeeds.

When a merge advances the Tor version in `build/tor/source.json` on `main`, **🚀✨** runs automatically with publication enabled. The release job verifies that the reviewed Tor lock still matches current main before it promotes images. The resulting publication triggers the full **🔒🧅** image audit.

Manual rebuilds with an empty `source_tag` use the main commit captured when the workflow is dispatched. Select branch `main` and enable `publish` to publish both stable and edge for AMD64 and ARM64 after all gates pass. The latest released version supplies the image tag namespace; main's managed version marker must still match it. A version bump requires a new release tag. Rebuilds record their actual source SHA in image labels and never move Git tags or create/edit a GitHub release.

```sh
# Rebuild and publish both variants from the selected main commit.
gh workflow run release.yml --repo r3bo0tbx1/tor-guard-relay --ref main -f publish=true
# Explicitly rebuild the original release source instead.
gh workflow run release.yml --repo r3bo0tbx1/tor-guard-relay --ref main -f source_tag=v2.2.0 -f publish=true
```

Schedules also rebuild their captured main commit under the latest released version, keeping merged fixes in subsequent rebuilds rather than replacing them with older tagged code. Publishing helpers come from the immutable reviewed policy commit. Manual dispatch defaults to validation without publication. The retention workflow defaults to a read-only registry inventory. Use its unified `rebuild-plan` operation to review recorded legacy images and superseded rebuilds against the latest audited publication; release-specific maintenance operations are no longer exposed.

The promotion job needs Docker Hub credentials and GitHub package permissions. Cross-registry promotion must be observed in the first maintainer-triggered run; local testing does not establish remote registry behavior.

### ✅ Required validation checks

The validation workflow preserves the four names required by the main branch ruleset: `🔍 Lint and Validate`, `🏗️ Build Docker Image`, `🧪 Integration Tests` and `🛡️ Security Scan`. The last three aggregate the complete stable/edge and AMD64/ARM64 candidate matrix, including behavioral acceptance and security policy. They run even after a dependency fails and succeed only when source validation and every image job succeed.

Each native runner uses Docker’s built-in builder for its single architecture. Candidates load as single manifests so the inspected image ID matches the archived image. Syft SBOMs and source evidence are retained separately. Published-image checks also run on matching hardware. Both runtime variants require BusyBox, busybox-binsh and ssl_client at 1.38.0-r13 or newer for CVE-2026-124747 and CVE-2026-38755. When a signed Alpine index lags, only a [reviewed BusyBox source build](../../build/busybox/README.md) for that architecture and revision can proceed. The runtime must still meet the floor. Rebuild and validate both architectures before publishing.

Candidate artifacts are replaced on workflow reruns. Architecture images are pushed by digest without staging tags; retained publication evidence records config IDs, architecture digests and index digests. Version and alias tags remain mutable for validated scheduled rebuilds.

### 🏷️ Registry presentation and safe cleanup

| Registry | Stable | Edge |
| --- | --- | --- |
| Docker Hub | `VERSION`, `latest` | `edge` |
| GHCR | `VERSION`, `latest` | `VERSION-edge`, `edge` |

The registry client is version/checksum pinned in `build/registry-tools.json`. Renovate proposes upstream version updates; review the release asset and update its checksum in that PR before merging. A stale checksum fails installation. PR validation rehearses archive import, digest-only publication, multi-platform indexes, tag-only deletion, rollback retention and repeated cleanup against an isolated local registry.

The cleanup helper defaults to planning. With `--apply`, it checks the retained manifest graph before and after each tag removal. It never deletes the original image manifest by digest. If GHCR requires package API deletion, only the unique tag-removal placeholder may be deleted, after validating its marker, digest and sole tag. Referenced untagged architecture versions must remain. The maintenance job needs package admin access for that fallback and Docker Hub tag-deletion/overview permissions; access failures stop the operation and retain the plan.

### 🧹 Retired container versions

For superseded rebuilds, see [🛡️ Registry storage and image protection](../../docs/REGISTRY-RETENTION.md). Weekly previews archive verified publication metadata through `retention_archive.py`. The daily check and manual apply share one path. Both require `RELAY_RETENTION_ENABLED=true`, `deletion_paused: false`, a complete signed GitHub fleet snapshot no older than 12 hours, a valid notice, an unchanged plan and verified offline recovery from the downloaded artifact. The default limit is one image graph per registry. Unknown content stays protected.

The **🗑️🧹** workflow keeps `inventory` as its read-only default. `rebuild-plan` reviews recorded legacy images and superseded rebuilds. Scheduled runs, `rebuild-apply` and `automatic-run` observe the normal cleanup interval. For additional reviewed batches use [backlog-plan and backlog-apply](../../docs/REGISTRY-RETENTION.md#reviewed-backlog-cleanup). All deletion paths require a completed publication, its later successful full **🔒🧅** audit and matching retained publication evidence. Active release runs block retirement. Publication and cleanup share a registry mutation lock.

Registry maintenance authenticates the pinned `regctl` client directly using password stdin, rather than depending on Docker CLI credential discovery. The job uses an isolated credential file in the runner's temporary directory, verifies both configured registry identities and removes the file even after a failure. Credentials are excluded from retained evidence. Authentication and rate-limit errors remain blocking; they are never interpreted as missing images or permission to delete.

The retention preview reads GHCR first and verifies each manifest by SHA256. It can reuse matching bytes from memory or the Docker Hub file supplied with `--manifest-cache`. Each hit requires a live HEAD with the exact digest. A HEAD 404 still requires an explicit missing-manifest response from GET.

With `--defer-on-quota`, a preview can save verified progress and return successfully with `plan_ready=false` and no plan file. Require `plan_ready=true` before using the preview. Apply rejects the deferral flag and independently rebuilds the plan. See [resuming a Docker Hub scan](../../docs/REGISTRY-RETENTION.md#-resume-a-docker-hub-scan).

The unified retention helper plans both registries before changing either. Docker Hub removes only unreferenced, recorded rebuild manifests and exact reviewed legacy graphs. GHCR removes eligible untagged package versions. Current aliases, complete architecture graphs, two recent builds, original-release images, deployment/rollback pins and unknown images are preserved. It rechecks identities during removal and verifies retained manifests/configs/layers and GitHub release records/assets afterward. Durable deployment records block blind retries after partial failures or lost runners.

GitHub releases **v2.0.0, v2.1.0 and v2.2.0**, their notes, source tags and downloadable SBOM/security assets remain available. Retired container tags no longer pull; the release assets are metadata/evidence rather than saved container images. Retained v2.2.0 digests provide rollback builds. Do not bulk-delete untagged versions or the container package itself.

```sh
gh workflow run cleanup.yml --repo r3bo0tbx1/tor-guard-relay --ref main -f operation=rebuild-plan
gh workflow run cleanup.yml --repo r3bo0tbx1/tor-guard-relay --ref main -f operation=automatic-run
```

### 📦 Dependency update boundaries

Renovate proposes Docker base, GitHub Actions, locked Go module, scanner-tool and upstream Lyrebird source-pin updates. Its `custom.regex` manager follows upstream `main` with `git-refs`, keeping all four `LYREBIRD_REVISION` occurrences synchronized. Source and Go updates require review and the full candidate matrix. The bot integration must be enabled separately; configuration does not run the bot.

Docker/toolchain, source and Go proposals can be created on any Renovate run without a weekly window. Security-alert PRs require review and bypass normal update scheduling. Review upstream changes against the independently maintained lock; patch a vulnerable Go dependency without waiting for a Lyrebird source commit when compatible.

Indirect Go updates are explicitly enabled. Renovate's OSV security PR coverage is limited to direct dependencies; Go source analysis and image scans cover additional findings that need maintainer triage. Do not assume the bot can automatically remediate every transitive vulnerability.

Routine Go minor, patch, digest and pin updates share one `🧅 Lyrebird Go dependencies` PR, including indirect modules. Review and validate the combined graph once per revision rather than merging individual dependencies and rebasing every remaining branch. Direct major and source-pin proposals retain separate review boundaries. Routine indirect major import-path changes wait for their upstream consumers to migrate. The [dependency lock guide](../../build/lyrebird/README.md#-pion-compatibility-boundary) records the five temporary Pion limits and when to reassess them.

GitHub/OSV security-fix proposals remain immediate and can cross routine compatibility/indirect-major restrictions, requiring review and passing candidate gates. The real Renovate behavior checks in PR/main validation verify that routine failures are filtered without suppressing security-fix candidates or losing their fixed-version constraints. These fixtures verify routing, not the existence or completeness of live advisory alerts. Reassess compatibility limits on Snowflake/source updates and indirect scan findings; use a maintained backport or exposure mitigation when a required fix cannot compile.

The `build/lyrebird` directory contains the reviewed Go graph, while the Docker builder fetches the pinned Lyrebird source. Renovate can propose a version with only its go.mod checksum. Both builders download the complete selected graph, authenticate module content through Go's checksum verification, verify the module cache, and require go.mod to remain unchanged before read-only compilation. Automatic toolchain switching is disabled: review and update the pinned builder when a dependency requires a newer Go version. Do not run `go mod tidy` in the lock-only directory; it needs the actual Lyrebird source to preserve the required packages.

Renovate groups stable Alpine base changes with the OCI base label and current documentation/helper-image references. Release notes and changelog records are excluded from these automatic updates. After a base proposal, run `python3 scripts/release/check-versions.py --write` and review the result; the consistency gate still rejects missing or unsynchronized references. A source merge does not replace published containers: use a validated `main` rebuild with publication enabled to update both variants in both registries, then verify the published digests and security audit.

<a id="expedited-security-response"></a>

### 🚨 Expedited security response

Do not wait for a scheduled rebuild or feature release when an applicable security fix is available. Update the affected source pin, Go lock, builder/base or component floor, run the full candidate gates and merge the reviewed change. Publish a manual main rebuild to refresh current image tags immediately, or publish a new patch tag for a dedicated release. Scheduled main rebuilds retain merged fixes. An explicit older-tag rebuild still uses that tag's source and dependency pins.

If no fix exists, assess exposure and mitigate it, for example by disabling an affected transport or reviewing a backport. HIGH/CRITICAL image findings and reachable Go findings block publication even without a fix. There is no automatic ignore list or severity downgrade. Any policy change for demonstrated non-applicability needs an explicit reviewed change with supporting evidence.

### 🔎 Continuous security watch

The read-only `🔒🧅 Security watch` workflow checks current pinned source/Go locks for both architectures on relevant main changes. Full published-image audits run every six hours, on manual dispatch, and after the `🚀✨` release workflow completes successfully. They independently scan the exact published stable/edge architecture digests from Docker Hub and GHCR using current advisory data, retaining manifests, image IDs and complete reports, including failure diagnostics, for 30 days. Failures appear in Actions; configure your GitHub Actions notifications to receive them.

This separates merge validation from audits of registry images that the merge has not replaced. A main-triggered source check can pass while the most recent published-image audit remains blocked. Its summary identifies that scope; it is not evidence that published findings are fixed. Scheduled, manual and post-release audits still fail on HIGH/CRITICAL findings or secrets. Candidate image security remains blocking in the main/PR validation pipeline.

The published-image lane performs package and secret assessment. Source reachability describes the current checkout, which can differ from a published release. GitHub schedules and advisory ingestion can be delayed. Tor source updates go through the reviewed draft PR and the existing publication workflow.

Each published-image summary shows the version/source labels, exact scanned image, HIGH/CRITICAL packages, installed versions and reported fixes. A main merge can pass candidate validation while the monitor flags older registry images. Publish the reviewed release tag, verify the replacement digests, then rescan them. The monitor retains its failure status while blocking findings remain; an unfixed finding requires exposure assessment and mitigation.

---

## Release Workflow

### 🧭 Maintainer publication order

1. Review the local branch, curated notes, compatibility changes and candidate evidence.
2. Push the branch yourself and open a PR; wait for all required checks on its latest revision.
3. Merge through the repository's review and linear-history policy.
4. Create and push the reviewed release tag yourself. Observe all four candidate gates before promotion.
5. Verify both architectures and exact published digests in Docker Hub and GHCR; retain evidence and rollback references. Refresh the Docker Hub overview from `docs/DOCKERHUB.md` with `sync-dockerhub-overview.py` and the authorized Docker Hub credentials. This metadata update is separate from image promotion.
6. Upgrade the real relay deliberately after encrypted recovery rehearsal, then check fingerprint continuity, fresh bootstrap and public reachability.

The release workflow uses immutable candidate evidence and promotes the same images. A main push does not publish a version; manual dispatch defaults to validation. Current reviewed policy is separate from tagged source. Trusted main verifies the full source and policy commit SHAs against reviewed ancestry before preparing separate immutable worktrees. Checkout credentials are not retained.

## 🛡️ Evidence and rollback

Retain source and security-policy SHAs, architecture, image ID/digest, Tor version, Alpine/OpenSSL packages, Lyrebird revision/Go dependency graph, Go reachability report, SBOM and the full vulnerability/secret report. Promotion blocks secrets, all HIGH/CRITICAL image findings, and reachable Go vulnerabilities regardless of a fixed version or severity label. Unfixed and lower-severity findings remain in the report for assessment. Scanner failures and malformed/incomplete reports fail closed. Never call a candidate published based only on a local build.

Preserve the previous validated image digest, deployment and encrypted backup before upgrading. Do not rewrite historical release descriptions when updating current examples.

---

## SBOM (Software Bill of Materials)

### What is SBOM?

SBOM provides transparency about software components and dependencies:

- **Security**: Identify vulnerable packages quickly
- **Compliance**: Meet regulatory requirements (NTIA, EO 14028)
- **Supply chain**: Track third-party components
- **Auditing**: Know exactly what's in your container

### SBOM Formats

**CycloneDX** (OWASP standard)
- JSON: Machine-readable, API-friendly
- XML: Enterprise tooling compatibility

**SPDX** (Linux Foundation standard)
- JSON: Modern, developer-friendly
- Tag-value: Traditional, widely supported

**Table** (Human-readable)
- Plain text listing of all packages
- Quick manual inspection

### Using SBOM Files

**Check for vulnerabilities:**

```bash
# After publication, download evidence for this checkout's managed version.
# Before publication, use the retained candidate artifacts from validation.
version=$(python3 scripts/release/check-versions.py --print-version)
curl --fail --location --output release-evidence.tar.gz \
  "https://github.com/r3bo0tbx1/tor-guard-relay/releases/download/v${version}/release-evidence.tar.gz"
mkdir release-evidence
tar -xzf release-evidence.tar.gz -C release-evidence
# Select one candidate's SBOM; the archive retains all four variants.
cp release-evidence/candidate-stable-amd64/sbom/sbom.cdx.json sbom.cdx.json

# Scan with Grype
grype sbom:sbom.cdx.json

# Scan with Trivy
trivy sbom sbom.cdx.json
```

**Integrate with security tools:**

```bash
# Import into Dependency-Track
curl -X POST "https://dtrack.example.com/api/v1/bom" \
  -H "X-Api-Key: $API_KEY" \
  -F "bom=@sbom.cdx.json"

# Analyze with Syft
syft sbom.cdx.json

# View package list
jq '.components[] | {name, version, type}' sbom.cdx.json
```

**Example SBOM Content:**

```json
{
  "bomFormat": "CycloneDX",
  "specVersion": "1.4",
  "version": 1,
  "metadata": {
    "component": {
      "type": "container",
      "name": "onion-relay",
      "version": "1.1.2"
    }
  },
  "components": [
    {
      "type": "library",
      "name": "alpine-baselayout",
      "version": "3.4.3-r2",
      "purl": "pkg:apk/alpine/alpine-baselayout@3.4.3-r2"
    },
    {
      "type": "library",
      "name": "tor",
      "version": "0.4.8.10-r0",
      "purl": "pkg:apk/alpine/tor@0.4.8.10-r0"
    }
  ]
}
```

## Best Practices

### Conventional Commits

Follow the [Conventional Commits](https://www.conventionalcommits.org/) specification:

```
<type>[optional scope]: <description>

[optional body]

[optional footer(s)]
```

**Benefits:**
- Automated changelog generation
- Semantic versioning hints
- Better commit history readability
- Easier rollback and debugging

### Version Numbering

Follow [Semantic Versioning](https://semver.org/) (SemVer):

- **MAJOR** (1.0.0 → 2.0.0): Breaking changes
- **MINOR** (1.1.0 → 1.2.0): New features (backward compatible)
- **PATCH** (1.1.1 → 1.1.2): Bug fixes (backward compatible)

**Examples:**
- `feat!: remove old ENV variables` → MAJOR bump
- `feat: add migration script` → MINOR bump
- `fix: resolve parsing error` → PATCH bump

### CHANGELOG.md Format

Use [Keep a Changelog](https://keepachangelog.com/) format:

```markdown
# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

## [v1.2.0] - 2025-01-14

### Added
- Migration assistant script for official Tor bridge image migration
- SBOM generation in CI/CD workflow
- Auto-generated release notes from conventional commits

### Changed
- Updated release workflow with SBOM integration
- Improved release notes generation with fallback mechanism

### Fixed
- OBFS4V parsing issue with values containing spaces
- Mermaid diagram rendering on GitHub

## [v1.1.1] - 2025-01-10

### Fixed
- Busybox compatibility in OBFS4V validation
- Numeric sanitization in diagnostic tools
```

## Troubleshooting

### Release Notes Not Generating

**Problem**: Auto-generation finds no commits

**Solution:**
```bash
# Check git history
git log --oneline

# Verify previous tag exists
git describe --tags --abbrev=0

# Specify previous version explicitly
version=$(python3 scripts/release/check-versions.py --print-version)
sh scripts/release/generate-release-notes.sh "$version" --output /tmp/release-draft.md
```

### Version Update Missing Files

**Problem**: Not all files were updated

**Solution:**
```bash
# Check what current version was detected
version=$(python3 scripts/release/check-versions.py --print-version)
sh scripts/release/update-version.sh "$version" --dry-run

# Search for old version manually
rg "RELAY_VERSION|Alpine|onion-relay:" README.md docs templates

# Verify managed fields without rewriting historical releases.
python3 scripts/release/check-versions.py
```

### SBOM Generation Fails

**Problem**: Syft can't access image

**Solution:**
```bash
# Ensure image exists locally or in registry
docker pull ghcr.io/r3bo0tbx1/onion-relay:2.2.1

# Generate SBOM locally for testing
docker run --rm \
  -v /var/run/docker.sock:/var/run/docker.sock \
  anchore/syft:latest \
  ghcr.io/r3bo0tbx1/onion-relay:2.2.1 \
  -o cyclonedx-json
```

### Workflow Permission Errors

**Problem**: `Resource not accessible by integration`

**Solution:** Ensure workflow has correct permissions:

```yaml
permissions:
  contents: write      # Create releases
  packages: write      # Push to GHCR
  security-events: write  # Upload SARIF
```

## Additional Resources

- **Conventional Commits**: https://www.conventionalcommits.org/
- **Semantic Versioning**: https://semver.org/
- **Keep a Changelog**: https://keepachangelog.com/
- **CycloneDX**: https://cyclonedx.org/
- **SPDX**: https://spdx.dev/
- **NTIA SBOM**: https://www.ntia.gov/sbom

## Contributing

When adding new release automation features:

1. Update this README with usage examples
2. Add tests for new functionality
3. Update `.github/workflows/release.yml` if needed
4. Follow existing script patterns (POSIX sh, color output, error handling)
5. Document all environment variables and options
