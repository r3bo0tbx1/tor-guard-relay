# 📦 BusyBox on stable and edge

Both images prefer the packages from their own signed Alpine repositories. A fresh build switches back to Alpine independently for each variant and architecture as soon as all three packages meet the security minimum. No operator setting or torrc change is needed.

| Signed Alpine result | Build decision |
| --- | --- |
| All three packages agree and meet the floor | Use Alpine directly. No BusyBox source download. |
| Exact architecture and older revision listed in [source.json](source.json) | Build the reviewed Alpine recipe for this target. |
| Unknown older revision, mixed packages, missing index, checksum or signature failure | Stop and investigate. |

## 🔍 Review an exception

1. Run `python3 scripts/testing/check-busybox.py --watch` and repeat with `--arch amd64`. Check the [stable and edge Alpine recipes](https://gitlab.alpinelinux.org/alpine/aports/-/tree/master/main/busybox) and review the security patches, config, build dependencies and test changes. This exception uses the same recipe tree on [stable](https://github.com/alpinelinux/aports/tree/4d62dac8d4f41291a4424ce7bc29773a53d72336/main/busybox) and [edge](https://github.com/alpinelinux/aports/tree/56d8982b5536a784f19e6f5dbb5a14c55d4d7b2a/main/busybox).
2. Download only the `main/busybox` directory from the exact aports commit and verify its contents against an independent checkout. Include the reviewed archive as [aports.tar.gz](aports.tar.gz) alongside the updated [source.json](source.json) in the same PR. Compare the [BusyBox source](https://busybox.net/downloads/) with the SHA-512 in APKBUILD. Pin both SHA-256 digests and the recipe version in a reviewed PR. The pinned hashes authenticate the inputs against that review. The disposable package key only signs the local outputs.
3. Limit `approved_from` to the affected architecture and exact old package revision. Require the same upstream version, a newer patch revision and a fixed version at or above the floor. Update the minimum in both Dockerfiles and [source.py](source.py) together when the policy changes.
4. Run native stable and edge checks on both architectures, including the normal Syft, Trivy, recovery and behavior gates. Review the final package versions and source evidence. A failed check blocks publication.
5. The scheduled and manual 🔒🧅 checks report Alpine availability and flag newer package revisions for review. When both variants pass on an architecture, remove its exception in a PR. An empty `approved_from` disables the fallback. Never expand this list automatically.

## 🔐 What ships

The builder checks the bundled recipe archive against its pinned SHA-256 before downloading BusyBox. The build needs no access to Alpine GitLab. If the upstream source download fails, the builder tries Alpine's distfiles mirror. Both locations must supply the same pinned bytes. A checksum mismatch stops the build immediately. Alpine's `abuild` checks the distfiles and applies the recipe patches. The unprivileged build runs both BusyBox test suites offline. It uses the upstream switch to omit Internet-dependent tests and, on affected builders, uses the equivalent numeric UTC offset in the date fixture. Under BuildKit user-mode QEMU, the kernel can report `exe` as the test script's name. In that case the fixture restores its own basename before running the original `pidof` assertions. Native runners use the unmodified process-name test. The compiled code and applet configuration follow Alpine's recipe.

The runtime rechecks the updated packages. Only a matching older set can be replaced together with the signed `busybox`, `busybox-binsh` and `ssl_client` APKs. Their public key is mounted for installation only. No signing key is installed in the final image.

A fallback image includes [corresponding source](https://busybox.net/license.html) at `/usr/share/busybox-source/` with the BusyBox archive, license, Alpine recipe and patches, lock and build scripts. Preserve these files when redistributing the image. The candidate inspector checks the bundle against the reviewed inputs. The regular image SBOM and vulnerability gates still apply.
