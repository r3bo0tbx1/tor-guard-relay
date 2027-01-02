# 🛡️ Registry storage without losing required images

Docker Hub's repository size includes more than its visible tag list. Replacing `latest`, `edge` or a version tag can leave older image indexes and architecture manifests behind. Deleting a tag does not establish that every old manifest has been removed.

This cleanup targets reviewed old **registry image manifests in Docker Hub and GHCR**. It does not prune Docker caches on relay servers, remove containers or volumes, touch torrc/keys, or delete GitHub release assets. Deployment inventories identify the images that must stay pullable; collecting one does not change a relay.

**An untagged image is not automatically disposable.** Current multi-platform images use untagged AMD64/ARM64 children. Remote deployments can also need an old digest even when no public tag points to it.

## 🧭 Preview first

**⏸️ Cleanup is opt-in.** Both manual and scheduled deletion require the Actions repository variable `RELAY_RETENTION_ENABLED` to equal `true` and the [retention policy](../build/registry-retention.json) to set `deletion_paused` to `false`. Leave the variable unset until you have verified fleet coverage and recovery. To pause, remove the variable and cancel any active or queued apply run. Reconcile any recorded attempts before restarting.

The **🗑️🧹** workflow runs a weekly inventory and preview, plus a daily eligibility check. New or expanded scopes require 14 full days of [public notice](REGISTRY-RETIREMENT-NOTICE.md). Every enrolled engine must have a valid signed report no more than 12 hours old.

Scheduled cleanup, `automatic-run` and `rebuild-apply` wait at least 14 days after a completed batch or notice edit. For extra maintenance between successful batches, use [reviewed backlog cleanup](#reviewed-backlog-cleanup).

```mermaid
flowchart TD
    Publication["🚀 Exact validated publication"] --> Audit["🔒🧅 Successful full audit"]
    Audit --> Evidence["📚 Recorded build digests + original release IDs"]
    Evidence --> Protect["🛡️ Current tags + two recent builds + deployed images"]
    Protect --> Preview["🗂️ Preview eligible old manifest graphs"]
    Preview --> Review["⏳ Published notice + 14 days + fresh deployment coverage"]
    Review --> Pause{"⏸️ Deletion paused?"}
    Pause -->|Yes| Report["📎 Preview only"]
    Pause -->|No| Backup["📦 Back up both batches and restore from downloaded copies"]
    Backup --> Intent["📋 Exact plan SHA256 + durable cleanup intent"]
    Intent --> Recheck["🔍 Recheck tags, package IDs and retained images"]
    Recheck --> Remove["🧹 Remove only verified superseded manifests"]
    Remove --> Verify["✅ Retained graphs and release assets unchanged"]
    style Protect fill:#e1bee7,stroke:#7b1fa2
    style Review fill:#fff59d,stroke:#f57f17
    style Verify fill:#b2fab4,stroke:#388e3c
```

| Always preserve | Eligible for preview |
| --- | --- |
| Every current public tag and its complete image graph | Superseded builds with recorded publication evidence |
| At least two distinct recent published/audited builds per variant | Builds outside the retained set and at least 14 days old |
| Original current-release image configs and their parent indexes | Only manifests not shared with a protected graph |
| Reviewed Docker image IDs and explicit digests | Only untagged GHCR package versions or unreferenced Hub manifests |
| Other tagged images and unknown GHCR images | Only exact reviewed legacy Hub graphs or recorded rebuilds |

Both registries are planned under the publication lock. Apply requires the exact plan SHA256, the current main revision, matching signed fleet data and unchanged live registry identities. Before each request, the workflow rechecks the notice, main revision and fleet. It checks retained layers before and after cleanup. Registry errors stop the batch. The helper never forces removal or deletes blobs directly. Reconcile each unconfirmed request before retrying because a timeout can still result in a deletion.

## ⏳ Keep the published notice valid

1. Keep [issue #127](https://github.com/r3bo0tbx1/tor-guard-relay/issues/127) open and preserve the `registry-retirement-policy-sha256` line. The [notice](REGISTRY-RETIREMENT-NOTICE.md) binds the rules and [legacy digest list](../build/retired-image-builds.json). Reuse the existing issue while the contract is unchanged.
2. In **Settings → Secrets and variables → Actions → Variables**, set `REGISTRY_RETIREMENT_NOTICE_URL` to that issue's URL. This is a public URL, not a secret or a credential.
3. Verify all [enrolled GitHub reports](GITHUB-FLEET.md) and protect any additional dormant or rollback images in the policy. The workflow derives coverage and the oldest observation in memory. Leave the tracked review fields unset or incomplete.
4. The daily check uses GitHub's issue creation/update timestamps in UTC. Notice edits restart the full window. A closed, foreign, bot-authored, untrusted or mismatched notice cannot authorize removal.
5. Once resumed, the workflow rechecks eligibility under the publication lock, builds both plans, saves the exact intent and applies only an unchanged plan. `automatic-run` checks the same rules on demand.

The notice announces the rolling policy as well as the exact initial legacy list. Later recorded superseded rebuilds must satisfy the same 14-day image age and protection rules. Changing the legacy list or retention contract invalidates the notice marker; regenerate the notice with `scripts/release/automatic-retention.py --notice-draft` and publish the updated contract before continuing. Adding protected digests or refreshing an honest fleet review does not expand deletion authority or reset the notice contract.

A nonempty apply creates a `registry-retention` deployment record before deletion. It records each requested and confirmed Hub digest or GHCR package ID. A missing confirmation stops the batch. Check the live registry against the deployment statuses and result artifact before acknowledging any failed deployment ID in `automatic.acknowledged_failed_deployments`. Interrupted operations block retries, including reruns. Acknowledging an attempt still starts a 14-day wait. A plan with zero targets leaves the interval unchanged.

**Reading the daily summary**

| State | What to do |
| --- | --- |
| ⏸️ `paused` | Review the preview. All deletion paths are disabled. |
| ⏳ `waiting` | Wait for the notice or interval deadline. |
| 🚫 `blocked` | Check the notice and fleet evidence. |
| ⚠️ `interrupted` | Reconcile the previous attempt before retrying. |
| ✅ `ready` | Inspect the apply result for confirmed removals. |

A scheduled pause produces a warning. Blocked or interrupted gates fail the daily run. A manual apply request fails whenever the gate is not ready. Build, PR validation and security monitoring schedules stay unchanged.

Maintenance authenticates `regctl` directly for Docker Hub and GHCR, with passwords passed through stdin. An isolated temporary client configuration avoids dependence on Docker CLI credentials or credential helpers and is removed after the job. The artifact paths exclude this credential file. The existing publication, protection and exact-plan gates still apply after login.

## 📥 Resume a Docker Hub scan

**A green run with a “Retention deferred” warning is incomplete.** The workflow saves verified progress when possible and skips recovery and deletion for both registries. It records no cleanup attempt and leaves the 14-day interval unchanged. The artifact can still contain readiness metadata.

1. Keep `RELAY_RETENTION_ENABLED` set to `false` during the initial review. Run **🗑️🧹 → rebuild-plan** on `main`.
2. Check the summary for verified cache hits, new manifest downloads and the remaining pull estimate. If planning deferred, wait for quota to replenish before running a **new** `rebuild-plan`. Large cold scans may take several runs.
3. Before enabling deletion, review `rebuild-retention.json` and match the plan hash and selected roots against `recovery-rehearsal.json`. An empty receipt provides no recovery evidence. Follow [Review and apply](#-review-and-apply-through-github) for activation and manual confirmation.

The planner checks [Docker Hub pull quota](https://docs.docker.com/docker-hub/usage/pulls/) with a HEAD request before and after the scan, every 16 new manifest downloads and when the estimate reaches the 20-pull reserve. With no quota header it budgets 120 new manifests per scan. A low reading or HTTP 429 during the initial Hub scan defers the preview. The reserve cannot guarantee enough quota for recovery or concurrent clients. Errors during recovery or final apply still fail the run. Reconcile any recorded attempt before retrying.

GitHub Actions caches only public Docker Hub manifest bodies by SHA256. Each restored body must hash to the requested digest and pass a fresh HEAD check. A missing or corrupt entry requires a fresh download. Fleet reports, registry tags, package IDs, credentials, recovery data and deletion decisions stay outside this cache. Cache eviction can slow the next scan without changing eligibility.

## 🔎 Discover deployed image identities safely

Run this on **each actual relay host**, including engines with stopped relay containers:

```sh
python3 scripts/utilities/relay-image-protection.py > relay-image-protection.json
```

From WSL, Docker Desktop's CLI can be selected explicitly:

```sh
python3 scripts/utilities/relay-image-protection.py --docker docker.exe
```

An existing remote Docker context can be selected with `--context CONTEXT`. The command only reads container image IDs and narrow image identity fields. It does not read relay ENV, torrc, keys, mounts or logs, and never starts/stops a container.

WSL can inspect a remote engine only through an existing authenticated connection, such as a Docker context over SSH. Installing Docker in WSL creates another local engine; it does not grant access to relay servers. Do not expose an unauthenticated Docker TCP socket. The collector includes a hashed engine identity so that two reports from the same engine cannot count as two servers.

Docker image IDs can represent a config digest or a manifest/index digest, depending on the engine's image store. The planner resolves either form and protects its parent indexes and architecture children. An unresolved deployment identity blocks the plan instead of being silently ignored.

Use `protected_image_ids` and `protected_digests` for additional rollback or dormant image pins. A local engine with zero relays cannot certify a remote fleet. External digest pins are invisible to the workflow.

### 🔏 Signed fleet reports

Weekly previews and both apply modes require [private GitHub repositories](GITHUB-FLEET.md) for the complete roster. Each host needs outbound access only. Never expose the Docker socket.

#### 🐙 GitHub storage

Follow the [private fleet setup guide](GITHUB-FLEET.md) to enroll each engine with its own private repository, writer credential and six-hour timer. Repository names belong only in local enrollment files and the Actions roster secret. Keep explicit rollback pins in place.

#### 🌐 Generic HTTPS storage for local preview only

Use a private object store with bearer-authenticated PUT and GET on a separate path for each engine. Keep it disabled until storage and the complete roster are available.

1. On each host, create a dedicated Ed25519 signing key with `ssh-keygen -t ed25519 -f /etc/relay-report/signing`. Use a private directory, restrict access to the collector and arrange noninteractive signing for the timer. Keep the private key on that host.
2. Store a write-only credential for that host's object in a mode-0600 `/etc/relay-report/upload.json`. Use the shape `{"url":"https://storage.example.invalid/reports/one","token":"WRITE_ONLY_PLACEHOLDER"}`. Redirects and query strings are rejected.
3. From a trusted checkout, run the following on a daily timer. Register the engine hash from the collector output independently, along with the first two fields of the public key. Include stopped containers and keep additional rollback digests pinned in the policy.

```bash
set -eo pipefail
python3 scripts/utilities/relay-image-protection.py |
  python3 scripts/release/fleet_reports.py send \
    --key /etc/relay-report/signing --endpoint /etc/relay-report/upload.json
```

4. For a local `fleet_reports.py preview`, supply `RELAY_FLEET_ROSTER` privately as a JSON array with one object per engine. Each object needs `engine_id_sha256`, `public_key` (without comment), `url` and a separate read-only `token`.
5. Supply the independently confirmed count via `--expected`, the owner via `--owner`, the tracked policy via `--policy` and a new private file via `--output`.

This local preview cannot authorize deletion. Do not replace the workflow’s private GitHub roster with these entries.

### 📋 Prepare a fleet-review proposal

The local helper validates one report per distinct engine and only adds protection. For a three-engine fleet, after accounting for dormant deployments and required rollback identities:

```sh
python3 scripts/release/review-fleet-protection.py \
  --report /tmp/relay-server-1.json \
  --report /tmp/relay-server-2.json \
  --report /tmp/relay-server-3.json \
  --expected-engines 3 --confirm-complete-fleet \
  --output /tmp/registry-retention-proposal.json
git diff --no-index build/registry-retention.json /tmp/registry-retention-proposal.json
```

Use the actual engine count and reports from the current collector. The helper rejects missing, duplicate, empty, future or more-than-seven-day-old inventories. It uses the **oldest observation** as the review timestamp, so rerunning it cannot renew stale evidence. Reports cover containers, including stopped ones; separately required rollback images must already be protected in the input policy before confirming coverage. Existing digest protection, migration windows and automatic settings remain intact. The helper creates a new proposal file, never overwrites the tracked policy, contacts no registry and deletes nothing.

Review the proposal and copy only the extra protected identities you need into the policy. Keep raw reports outside the repository. The local seven-day review window is separate from the live workflow’s 12-hour limit.

The policy also explicitly protects the original release's stable and edge parent indexes, identified by comparing their architecture config IDs with the retained release archive. These digest entries are rollback protection, not a release-version setting. Keep them until their retirement is separately reviewed; replacing a public version tag does not retire these protected copies.

### 🔄 After a new project release

Publishing v2.2.1 does not automatically retire v2.2.0 or remove explicit digest protection. Keep the old deployed images and required rollback copies until the replacement has been verified on the fleet. Then collect fresh inventories and review the proposed protection diff. The currently reviewed initial legacy list covers v2.0.0/v2.1.0; expanding that list to another release requires a revised public notice and its full migration window. Routine evidence-backed superseded rebuilds continue through the existing rolling policy.

## 🍓 ARM64 and other operators

Protection is applied to complete multi-platform builds, not just the architectures found on the maintainer's servers. Every retained stable/edge index keeps both its AMD64 and ARM64 images. Raspberry Pi deployments using the supported ARM64 image remain covered even when the reviewed fleet uses AMD64.

A complete deployment review covers the maintainer's known fleet; it cannot discover third-party digest pins. Before retiring older digests, publish the proposed digests and retirement date so other operators can request protection or migrate. Pulling an explicitly retired digest will stop working regardless of architecture. Unknown Docker Hub manifests remain outside this helper's deletion targets.

## 🧹 Review and apply through GitHub

1. Open **Actions → 🗑️🧹 → Run workflow**, select `main`, choose `rebuild-plan` and run it.
2. Check the run summary and `automatic-gate.json` in the **rebuild-retention** artifact for the notice deadline and fleet review status. Review `rebuild-retention.json` for the protection graphs, original-release IDs and eligible deletion targets. Manual previews copy the selected graphs into temporary OCI layouts and test offline restoration. Match `recovery-rehearsal.json` to the plan hash and every selected root. An empty receipt means no batch was selected. The preview uploads only metadata and the receipt. Weekly previews skip these extra downloads.
3. Compare `eligible_count`, `batch_roots` and `deferred_count` per registry. The default batch selects one root per registry, with at most five manifests per root on average. Shared children stay protected while another parent needs them. Deferred items are reconsidered from scratch. Stop here while paused.
4. [Rehearse offline recovery](#-rehearse-recovery-before-any-retirement). Confirm the owner has granted package administration to the workflow for GHCR and the Docker Hub credential allows deletion. Check the retention period and storage quota. **The recovery artifact includes full image layers from the public registries and the preview. Anyone with Actions artifact read access can download them.** Only opt in if this visibility is acceptable.
5. To authorize the next eligible scheduled run, set **Settings → Secrets and variables → Actions → Variables → `RELAY_RETENTION_ENABLED`** to `true`. An already mature notice can allow cleanup on the next daily check. `automatic-run` runs that check immediately. For manual `rebuild-apply`, obtain a new enabled `rebuild-plan` and supply its `plan_sha256`. A refreshed report or changed plan requires a new preview.
6. For each batch the job uploads `registry-recovery-<run>-<attempt>` for up to 90 days, downloads it and restores both registries’ selected graphs offline before starting the durable deletion record. Inspect confirmed removals and verify retained pulls. Keep independent backups for longer-term recovery.

GitHub release notes, source tags and uploaded assets are preserved. They are not backups of container layer data.

### Reviewed backlog cleanup

Only the exact timing amendment to issue #127 can use the original migration window. The `automatic.backlog_migration` record pins the issue ID, amended text, unchanged contract and [first successful retirement](https://github.com/r3bo0tbx1/tor-guard-relay/actions/runs/53144459951). GitHub must confirm that the recorded deployment started after the original 14 days and succeeded before the edit. The gate records `prior_migration_deployment` when this rule applies. A changed legacy list, different notice or unverified deployment cannot use this proof. Remove the record when replacing this notice or expanding scope.

Use this when eligible builds accumulate faster than scheduled cleanup removes them. Each manual dispatch can apply **one reviewed batch** across Docker Hub and GHCR. It can follow a successful cleanup without waiting another 14 days. The scheduled interval then starts from the latest successful nonempty batch.

1. Open **Actions → 🗑️🧹 → Run workflow** on `main`. Choose `backlog-plan` and set `backlog_graphs` from 1 to 5. This is the maximum per registry. The preview tries smaller batches when time or Docker Hub quota is tight. One graph can include multiple architecture and attestation manifests.
2. In **rebuild-retention**, require a ready `automatic-gate.json`, a complete `rebuild-retention.json` and a matching `recovery-rehearsal.json`. Check each registry’s selected roots, actual targets, protected tags and fleet coverage. Stop on deferral, an empty batch, a missing receipt or a failed restore.
3. After review, start a **new** `backlog-apply` on `main` with the **same ceiling** you selected in step 1 and the full `plan_sha256` from that preview. For example, if you requested 5 and the preview selected 2, enter 5 again. Apply can only use the exact reviewed selection. A changed source revision, graph ceiling, fleet snapshot or plan requires a fresh preview.
4. Check `automatic-retention-result` for a completed batch and compare removals against the reviewed plan. Keep the independent recovery artifact. If a deletion was attempted and the batch did not complete, reconcile it before proceeding. Never rerun an apply job.
5. When a successful batch leaves deferred targets, a separate read-only job prepares the next **rebuild-retention** artifact in the same run. Repeat from step 2 with its new hash. The previous hash cannot authorize the next batch. If that preview fails or defers, check the completed batch first, then start a new `backlog-plan`. Stop when both registries have zero eligible targets.

The exact published notice must match the [reviewed notice](REGISTRY-RETIREMENT-NOTICE.md). The migration window, minimum image age, pause switch, reconciliation wait, publication lock, signed fleet reports and independent recovery checks still apply. Acknowledged interruptions retain their full waiting period.

The preview measures verification time separately for protected snapshots and layer availability. It budgets two layer passes per registry, snapshot checks at entry and exit and before and after each removal, plus time for planning, recovery and safety margins. It counts the Hub manifests needed for both recovery copies and deletion checks, with a reserve of at least 20 pulls. If even the smallest batch cannot fit, the preview defers without issuing a plan. Before recording deletion intent, apply measures again against the remaining five-hour job budget. It stops if time or quota is insufficient. A timeout or failure after intent still requires reconciliation.

Up to six independent reads can run concurrently. Deletion requests remain sequential. Verified configuration bytes are reused within one process only after a fresh registry HEAD confirms the digest. Missing digest headers trigger another download and SHA256 check. Tags, manifests, package identities and signed fleet reports are checked live. Schedule a fresh preview after inventory refreshes to reduce the risk of a report changing mid-batch.

### 📦 Rehearse recovery before any retirement

Use the downloaded `rebuild-retention.json` from a paused preview and the project's verified `regctl`. Choose a new directory on independent storage outside the checkout. The first command reads exact batch roots from both registries and copies their full OCI graphs. The second works from that storage alone and can be repeated on a disconnected machine.

```bash
python3 scripts/release/registry_recovery.py --preview rebuild-retention.json \
  --directory /mnt/relay-backups/batch-001
python3 scripts/release/registry_recovery.py --preview rebuild-retention.json \
  --directory /mnt/relay-backups/batch-001 --offline
```

Keep the reviewed plan with the archive. Compare its plan hash and restored roots with the receipt. An empty list means no batch was backed up. Each rehearsal copies into fresh temporary OCI layouts and checks digests and sizes down to the layers. No command pushes images or activates a relay. A successful local rehearsal does not authorize cleanup.

## 📦 What this does and does not reclaim

After each successful weekly preview, a separate job writes one `registry-evidence` GitHub deployment record per previously unrecorded verified publication, including historical runs whose artifacts are still available. It stores source, publication and audit IDs, timestamps, tags and exact manifest and config digests. It has no registry write credentials. Manual previews leave these records unchanged.

The collector compares available publication artifacts with archived identities and rechecks successful publication and follow-up audit history, source ancestry and live registry identities. Missing history cannot authorize deletion. Inconsistent evidence stops planning. The latest publication still requires a fresh download of `published-manifests.json`, and the original release needs its `release-evidence.tar.gz`. These records contain metadata only. They cannot restore deleted image layers.

The repository or organization retention limit can shorten the workflow's request. In **Settings → Actions → General**, set the check, workflow run, status, artifact and log retention period to 90 days, subject to the organization limit. Check the uploaded artifact's actual expiry; a seven-day cap cannot retain publication evidence through the 14-day image grace period. Changed settings apply to new evidence and do not recover expired artifacts. Keep the deletion gates intact if evidence is unavailable. See [GitHub's retention settings](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/enabling-features-for-your-repository/managing-github-actions-settings-for-a-repository#configuring-the-retention-period-for-checks-workflow-runs-commit-statuses-artifacts-and-logs-in-your-repository).

Docker Hub does not expose an untagged manifest catalogue through the documented tag-list endpoint. This helper therefore targets **known recorded build digests** plus exact authenticated legacy graphs in `build/retired-image-builds.json`, not every object contributing to the repository size. The initial legacy list identifies 74 indexes and their 370 manifests from the reviewed inventory. Live graph, version and architecture identities must match that list; unknown objects remain outside the deletion scope. This preview cannot promise to reclaim the entire displayed repository size.

Docker Hub's **Image Management → Preview and delete** shows affected indexes/images and a reclaim estimate. Do not select all untagged rows: some belong to current indexes. Manifest deletion and storage accounting can complete asynchronously, so the displayed size may not change immediately. See [Docker Hub Image Management](https://docs.docker.com/docker-hub/repos/manage/hub-images/manage/) and [manifest deletion](https://docs.docker.com/reference/api/registry/latest/operations/DeleteImageManifest/).

The obsolete `prune-old-plan` and `tidy-v2.2.0` workflow operations have been removed. Use `rebuild-plan` for the current evidence-backed legacy/rebuild preview; `rebuild-apply` and `automatic-run` enforce the same notice, protection and exact-plan gates. Historical helpers remain available for regression rehearsals, without exposing a release-specific mutation path in the workflow.
