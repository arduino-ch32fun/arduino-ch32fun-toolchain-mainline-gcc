# Building on Linux

Run these commands from the repository root, in a path without spaces. Use Python 3.12 or newer and allow several hours and tens of gigabytes of free disk space for a full build.

## Install dependencies

On Debian or Ubuntu:

```sh
sudo apt-get update
sudo apt-get install build-essential python3 python3-venv git gawk bison flex texinfo libgmp-dev libmpfr-dev libmpc-dev zlib1g-dev pkg-config

python3 -m venv build/host-tools
build/host-tools/bin/pip install meson==1.12.1 ninja==1.13.2
export PATH="$PWD/build/host-tools/bin:$PATH"
```

On other distributions, install the equivalent packages.

## Prepare the sources

Fetch the pinned source submodules:

```sh
git submodule update --init --recursive
```

## Build the toolchain

```sh
export CFLAGS="-O2 -g0 -std=gnu17"
export CXXFLAGS="-O2 -g0"

python3 scripts/build.py build_all --build-dir build/toolchain -j8
```

This builds binutils, GCC, and both single-threaded and multithreaded C/C++ libraries.

Patches are applied automatically to separate source copies.

Change `-j8` to suit your available memory and CPU cores.

The tools are installed in `build/toolchain/install/bin`.
