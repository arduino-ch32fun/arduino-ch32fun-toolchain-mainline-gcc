#!/usr/bin/env bash
set -euo pipefail
system=${1:?PlatformIO system required}
version=${2:-16.2.0}
jobs=()
if [[ -n ${CH32_BUILD_JOBS:-} ]]; then
  if [[ ! $CH32_BUILD_JOBS =~ ^[1-9][0-9]*$ ]]; then
    echo 'CH32_BUILD_JOBS must be a positive integer' >&2
    exit 1
  fi
  jobs=(-j "$CH32_BUILD_JOBS")
fi
# Host debug symbols are stripped from releases; avoid their build-time disk cost.
# GMP configure probes predate GCC 15's default GNU C23 dialect.
export CFLAGS="-O2 -g0 -std=gnu17" CXXFLAGS="-O2 -g0"
# Date tags name releases; packages retain the compiler version.
if [[ "${CI_REF_TYPE:-}" == tag && "${CI_REF_NAME:-}" == v* ]]; then version="${CI_REF_NAME#v}"; fi
python3 -c 'import re,sys; assert re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?",sys.argv[1]), "Invalid release version"' "$version"
# Only the Linux producer builds target libraries; other hosts use cross-release.py.
if [[ "$system" != linux_x86_64 || "$(uname -s)" != Linux ]]; then
  echo 'The shared-library producer requires Linux x86-64' >&2
  exit 1
fi
# Use runner tools when present; keep any missing Python tools job-local.
missing=()
command -v meson >/dev/null || missing+=('meson==1.12.1')
command -v ninja >/dev/null || missing+=('ninja==1.13.2')
if (( ${#missing[@]} )); then
  python3 -m venv build/ci-tools
  build/ci-tools/bin/python -m pip install "${missing[@]}"
  export PATH="$PWD/build/ci-tools/bin:$PATH"
fi
python3 -m unittest discover -s tests -p 'test_*.py'
native_system=$(python3 -c 'import sys; sys.path.insert(0,"scripts"); from host_platform import native_system; print(native_system())')
if [[ "$system" != "$native_system" ]]; then
  echo "Cannot build $system on $native_system" >&2
  exit 1
fi
build_dir="$PWD/build/ci-$system"
python3 scripts/build.py build --standalone-host --download-prerequisites --build-dir "$build_dir" "${jobs[@]}"
python3 scripts/build.py profiles --build-dir "$build_dir" "${jobs[@]}"
python3 tests/verify_binutils.py --objdir "$build_dir/obj/binutils" --srcdir "$build_dir/src/binutils"
python3 tests/verify_gcc.py --prefix "$build_dir/install"
python3 tests/verify_picolibc.py --prefix "$build_dir/install" --profile single
python3 tests/verify_picolibc.py --prefix "$build_dir/install" --profile multi --direct-profile
python3 scripts/package_static.py --build-dir "$build_dir" --system "$system" --version "$version"
# Test the delivered archive after stripping and relocation, not just the build tree.
python3 ci/smoke-release.py --archive "build/releases/toolchain-riscv-$version-picolibc-static-$system.tar.gz" --system "$system"
