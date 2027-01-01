# 🔏 Signed fleet reports on GitHub

Each Linux host sends a signed Docker inventory every six hours. [🗑️🧹 Registry retention](REGISTRY-RETENTION.md) verifies the reports and adds their image IDs to the existing protections. The workflow never connects to your servers. Deletion requires a separate opt-in.

## 1. 🐙 Prepare private storage

Create a private, non-fork GitHub repository for each monitored Docker engine under the relay project's account. Initialize its `main` branch with a README and leave it free of workflows. Use a dedicated name of up to 100 lowercase letters, digits, dots, underscores or hyphens, starting with a letter or digit. Keep the names and their host mapping out of the public project. Each successful refresh creates a commit only in the corresponding private repository.

Assign a unique two-digit slot to each engine, starting at `01` with no gaps. Keep an independent count of the full fleet. The reader validates the slot sequence, private repository metadata, signature and engine identity for every enrolled host.

Create one writer per host and one shared reader using [fine-grained personal access tokens](https://github.com/settings/personal-access-tokens/new) with **Only select repositories**.

- Each writer gets **Contents → Read and write** on its own inventory repository only. It reads the previous signed file and supplies its current blob SHA when updating [inventory.json through the Contents API](https://docs.github.com/en/rest/repos/contents#create-or-update-file-contents).
- The reader gets **Contents → Read-only** on all enrolled inventory repositories. Store it only in the relay project's Actions secrets.
- Keep the required metadata access. Leave every other permission unset. Exclude the public project from all inventory tokens. Record the expiration dates privately and rotate before expiry.

Each reporting host needs systemd 250+ with [systemd-creds](https://man7.org/linux/man-pages/man1/systemd-creds.1.html), Bash, Python 3.10+, the Docker CLI, OpenSSH with `ssh-keygen -Y` support, a synchronized clock and outbound HTTPS to `api.github.com`. The installer targets the local rootful Docker socket at `/var/run/docker.sock`. It inspects running and stopped containers. Retain separate rollback and dormant deployment pins.

## 2. 🖥️ Enroll each host once

From a trusted checkout, run the installer on each host. Replace `01` with that host's assigned slot.

```bash
sudo /usr/bin/python3 -IB scripts/utilities/install-relay-inventory.py --slot 01
```

At first enrollment, enter the exact private repository in `owner/name` format at the hidden prompt. The installer reuses this binding on upgrades. Enter the matching writer token at the hidden prompt. Keep tokens out of commands, Git and logs. The installer stores a dedicated signing key, writer credential and enrollment under `/etc/relay-report/`. It copies the reporter into `/usr/local/lib/relay-inventory/` and installs the service and timer. It preserves the existing key on upgrades and refuses a changed slot, key or engine identity.

The installer encrypts the writer token and roster entry with the host's systemd key. The service loads them into its runtime credentials directory for each run. Root on the host can still decrypt them. Keep the signing key and host key private.

To retrieve only the roster entry for step 3, run this separately in a private terminal with session recording disabled. Copy the JSON object directly into the private roster. Keep it out of logs, screenshots and public issues.

```bash
sudo systemd-creds decrypt --name=config.json /etc/relay-report/config.json.cred -
```

Run the first submission on each host.

```bash
sudo systemctl start relay-inventory.service
sudo systemctl status relay-inventory.service --no-pager
```

Check that only the intended private repository received `inventory.json`. A successful oneshot service may show **inactive (dead)** after completion. The report contains an engine hash, owner, observation time, relay count, image identities, schema, review flag and signature. It excludes hostnames, container names, logs, addresses, ENV, torrc and relay keys. GitHub still sees the connection source. Older reports remain in private Git history.

Enable the schedule on each host after checking its first submission.

```bash
sudo systemctl enable --now relay-inventory.timer
systemctl list-timers relay-inventory.timer --all
```

For a local snapshot on any enrolled host with `jq` installed, run the collector alone. This command reads running and stopped containers. It does not sign or upload anything.

```bash
sudo /usr/bin/python3 -IB /usr/local/lib/relay-inventory/relay-image-protection.py \
  --owner r3bo0tbx1 | jq -e '{observed_at, relay_containers, protected_image_ids, protected_digests}'
```

The count includes containers that share an image, so two relays can show one image ID. Check the last successful submission separately with `sudo journalctl -u relay-inventory.service -n 10 --no-pager`. Keep the signing pipeline unchanged.

The timer runs at 00, 06, 12 and 18 UTC with up to ten minutes of jitter. It catches up after downtime. Failed runs retry at five-minute intervals, limited to three starts per hour. Each attempt reads the current file again. Inspect failures with `sudo journalctl -u relay-inventory.service -n 20 --no-pager`.

## 3. 🛡️ Connect the protected preview

In **tor-guard-relay → Settings → Secrets and variables → Actions**, set both secrets first and the variable last.

| Type | Name | Value |
| --- | --- | --- |
| Secret | `RELAY_FLEET_READ_TOKEN` | The read-only token for all enrolled inventory repositories |
| Secret | `RELAY_FLEET_ROSTER` | A single JSON array containing all decrypted roster entries, separated by commas |
| Variable | `RELAY_FLEET_ENGINE_COUNT` | Independently confirmed number of enrolled engines |

Each roster object contains exactly `slot`, `github_repository`, `engine_id_sha256` and `public_key`. Use the objects obtained directly on the servers. Do not trust keys copied from an uploaded report. Keep the roster secret even though it contains no private keys.

Leave `RELAY_RETENTION_ENABLED` unset. Run **Actions → 🗑️🧹 → Run workflow → main → rebuild-plan**. Expect **Verified all enrolled engine reports** and a paused preview. Inspect the oldest observation and protected graphs. Public workflow artifacts include image digests. The raw reports and roster stay out of those artifacts.

The workflow requires a complete GitHub roster, reader and independent count. Missing, invalid, duplicate, future or more-than-12-hour-old reports stop the workflow. Even a normal timer refresh changes the signed snapshot and requires a fresh plan. Never reduce the count to work around an offline engine.

Keep each inventory signing key on its own server. Only the public key belongs in the roster. Leave these keys out of your personal GitHub signing and authentication settings. The runner verifies the report signature directly against the roster.

Before enabling cleanup, account for dormant deployments and rollback digests separately. Keep [issue #127](https://github.com/r3bo0tbx1/tor-guard-relay/issues/127) open. Follow the [activation and recovery procedure](REGISTRY-RETENTION.md#-review-and-apply-through-github) and review the visibility of the recovery artifact.

## 4. 🔧 Maintenance

- If you tested the earlier plaintext installer, stop the timer and service first. Verify the slot, repository and engine against your private roster. Revoke the old writer token and retire only the legacy `/etc/relay-report/config.json` and `/etc/relay-report/github.token` files. Preserve `signing` and `signing.pub`. Repeat step 2 with the same binding and a fresh token. Confirm the roster entry still matches before enabling the timer.
- To update the reporter, rerun the same installer from a reviewed checkout. To rotate a writer token, append `--rotate-token`. Test the new credential before revoking the old one.
- For HTTP 401, 403 or 404, check expiry, permissions, owner, repository visibility and the initialized default branch. For a write conflict, inspect the existing report and other writers. Never force an overwrite.
- If the Docker engine or signing key changes, pause the timer and review the old and new image pins before re-enrollment. A changed key cannot silently replace an existing signed file.
- To stop reports, use `sudo systemctl disable --now relay-inventory.timer` and `sudo systemctl stop relay-inventory.service`. Revoke that writer credential. Keep the roster and expected count intact while investigating missing coverage.
