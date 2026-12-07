#!/usr/bin/env bash
set -euo pipefail

# Run on the Ubuntu 24.04 VM, where GitHub's preinstalled tools are available.
# Install only missing tools, and only the cross compiler needed by this job.
# Inventory: https://github.com/actions/runner-images/blob/main/images/ubuntu/Ubuntu2404-Readme.md
system=${1:-linux_x86_64}
requirements=(
  gcc:build-essential g++:build-essential make:make git:git
  python3:python3 gawk:gawk bison:bison flex:flex makeinfo:texinfo
  curl:curl wget:wget xz:xz-utils pigz:pigz
  file:file readelf:binutils objdump:binutils ar:binutils ranlib:binutils
  nm:binutils strip:binutils tar:tar perl:perl pkg-config:pkgconf
)
case "$system" in
  linux_x86_64) ;;
  windows_amd64)
    requirements+=(x86_64-w64-mingw32-gcc-posix:gcc-mingw-w64-x86-64-posix
                   x86_64-w64-mingw32-g++-posix:g++-mingw-w64-x86-64-posix) ;;
  windows_x86)
    requirements+=(i686-w64-mingw32-gcc-posix:gcc-mingw-w64-i686-posix
                   i686-w64-mingw32-g++-posix:g++-mingw-w64-i686-posix) ;;
  windows_arm64) ;; # Pinned LLVM-MinGW below supplies the ARM64 Windows tools.
  linux_aarch64)
    requirements+=(aarch64-linux-gnu-gcc:gcc-aarch64-linux-gnu
                   aarch64-linux-gnu-g++:g++-aarch64-linux-gnu) ;;
  darwin_x86_64|darwin_arm64)
    # Keep the compiler, Mach-O linker and object tools on the same LLVM release.
    requirements+=(clang-18:clang-18 llvm-ar-18:llvm-18 llvm-ranlib-18:llvm-18
                   llvm-nm-18:llvm-18 llvm-strip-18:llvm-18 ld64.lld-18:lld-18) ;;
  *) echo "Unknown package system: $system" >&2; exit 1 ;;
esac

# A cross compiler on PATH is not enough: packaging also needs its matching
# object inspection and stripping tools. Check the entire set before APT runs.
if [[ "$system" == windows_amd64 || "$system" == windows_x86 || "$system" == linux_aarch64 ]]; then
  triple=aarch64-linux-gnu
  [[ "$system" != windows_amd64 ]] || triple=x86_64-w64-mingw32
  package=binutils-$triple
  [[ "$system" != windows_amd64 ]] || package=binutils-mingw-w64-x86-64
  if [[ "$system" == windows_x86 ]]; then
    triple=i686-w64-mingw32
    package=binutils-mingw-w64-i686
  fi
  for tool in ar as ranlib nm ld strip objdump; do
    requirements+=("$triple-$tool:$package")
  done
fi

missing=()
for requirement in "${requirements[@]}"; do
  command -v "${requirement%%:*}" >/dev/null || missing+=("${requirement#*:}")
done
# A Python executable alone does not guarantee that its venv module is installed.
python3 -c 'import venv, ensurepip' 2>/dev/null || missing+=(python3-venv)
if (( ${#missing[@]} )); then
  mapfile -t missing < <(printf '%s\n' "${missing[@]}" | sort -u)
  sudo apt-get update
  sudo apt-get install -y --no-install-recommends "${missing[@]}"
fi

# Select POSIX MinGW explicitly instead of relying on the runner's alternatives.
if [[ "$system" == windows_amd64 || "$system" == windows_x86 ]]; then
  triple=x86_64-w64-mingw32
  [[ "$system" != windows_x86 ]] || triple=i686-w64-mingw32
  mkdir -p "$RUNNER_TEMP/ch32-tools"
  ln -sf "$(command -v "$triple-gcc-posix")" "$RUNNER_TEMP/ch32-tools/$triple-gcc"
  ln -sf "$(command -v "$triple-g++-posix")" "$RUNNER_TEMP/ch32-tools/$triple-g++"
  echo "$RUNNER_TEMP/ch32-tools" >> "$GITHUB_PATH"
fi

if [[ "$system" == windows_arm64 ]]; then
  toolchain=llvm-mingw-20261202-ucrt-ubuntu-22.04-x86_64
  archive="$RUNNER_TEMP/$toolchain.tar.xz"
  curl -fL --retry 3 \
    "https://github.com/mstorsjo/llvm-mingw/releases/download/20261202/$toolchain.tar.xz" \
    -o "$archive"
  printf '%s  %s\n' a6e2251b0e80035795726afe6b8f5be7c095826ff28434188ce18c4b82f0802b "$archive" | sha256sum -c -
  tar -xJf "$archive" -C "$RUNNER_TEMP"
  rm "$archive"
  echo "$RUNNER_TEMP/$toolchain/bin" >> "$GITHUB_PATH"
fi

if [[ "$system" == darwin_* ]]; then
  echo /usr/lib/llvm-18/bin >> "$GITHUB_PATH"
  # Fetch the same pinned SDK directly; no container image is needed.
  sdk_archive="$RUNNER_TEMP/MacOSX11.3.sdk.tar.xz"
  curl -fL --retry 3 \
    https://github.com/phracker/MacOSX-SDKs/releases/download/11.3/MacOSX11.3.sdk.tar.xz \
    -o "$sdk_archive"
  printf '%s  %s\n' cd4f08a75577145b8f05245a2975f7c81401d75e9535dcffbb879ee1deefcbf4 "$sdk_archive" | sha256sum -c -
  tar -xJf "$sdk_archive" -C "$RUNNER_TEMP"
  rm "$sdk_archive"
  echo "CH32_MACOS_SDK=$RUNNER_TEMP/MacOSX11.3.sdk" >> "$GITHUB_ENV"
fi

python3 -c 'import sys; assert sys.version_info >= (3,12)'
printf 'Available CPUs: %s\n' "$(nproc)"
free -h
df -h .
