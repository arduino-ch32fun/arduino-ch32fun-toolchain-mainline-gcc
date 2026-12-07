#!/usr/bin/env bash
set -euo pipefail
# Only this job builds RISC-V libraries. Archive the installed tree directly to
# avoid duplicating it on the standard runner's limited working disk.
bash ci/github/build-release.sh linux_x86_64
tar -C build/ci-linux_x86_64 -cf - manifest.json profiles-manifest.json install | pigz -9 > build/shared-toolchain.tar.gz
sha256sum build/shared-toolchain.tar.gz > build/shared-toolchain.tar.gz.sha256
