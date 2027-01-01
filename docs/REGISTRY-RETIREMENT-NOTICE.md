# 🧹 Container image retention notice

We retire older container images from Docker Hub and GHCR. We wait 14 full days after publishing or editing this notice before removing any eligible images.

**Scheduled cleanups** are at least 14 days apart.

**Additional cleanup** may take place between scheduled runs whenever maintainers deem it necessary, for example to clear a backlog or manage storage. Each additional batch requires a reviewed deletion plan and the same image age, deployment protection and recovery checks. The workflow may enforce a longer wait.

We protect current stable and edge images, their AMD64 and ARM64 components, original releases and reviewed deployment and rollback digests. We keep at least 2 recent builds per variant. Superseded builds must be at least 14 days old before removal.

The exact initial legacy digest list is in [build/retired-image-builds.json](https://github.com/r3bo0tbx1/tor-guard-relay/blob/main/build/retired-image-builds.json). Only those reviewed digests and superseded builds covered by the rolling retention policy are eligible.

Operators pinned to older digests should migrate or request protection before the window ends. Fresh pulls of retired digests will fail, including on ARM64. Running containers alone do not guarantee a future pull. Verify encrypted recovery backups and relay fingerprints when upgrading.

Before each batch, we verify fresh fleet reports, publication and security evidence, live registry data and an offline restore of the selected images. Interrupted cleanup requires reconciliation. GitHub releases, source tags and uploaded release assets remain available.

registry-retirement-policy-sha256: 3b75ea6eea41df1cab1a0ed9f0b4a6af1f8423d8e0f66497465c762359cd7256
