#!/usr/bin/env python3
"""Build host tools on Linux using one previously built RISC-V library set."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

# Import the shared build rules directly from this checkout.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build as builder

# Select the foreign package host, shared target build, job limit, and release version.
parser = argparse.ArgumentParser(description=__doc__)

parser.add_argument("--system", required=True, choices=("windows_amd64", "windows_x86", "windows_arm64", "linux_aarch64", "darwin_x86_64", "darwin_arm64"))
parser.add_argument("--shared", type=Path, default=Path("build/shared"))
parser.add_argument("--jobs", type=int, default=os.cpu_count() or 1)
parser.add_argument("--version", default="16.2.0")
args = parser.parse_args()

# Cross-builds are performed on Linux and require at least one compiler job.
if sys.platform != "linux" or args.jobs < 1:
    parser.error("requires Linux and a positive job count")

# Load the shared base and profile provenance before reusing any RISC-V files.
shared = args.shared.resolve()
base = json.loads((shared / "manifest.json").read_text())
profiles = json.loads((shared / "profiles-manifest.json").read_text())

# Reject artifacts from a different source revision, patch set or library matrix.
if (
    base["sources"] != builder.inputs()
    or base["compiler_matrix"] != builder.COMPILER_MATRIX
    or base["multilib"] != builder.MULTILIB
    or base["libc_options"] != builder.picolibc_options("single")
    or base["libstdcxx_options"] != builder.LIBSTDCXX_OPTIONS
    or base["picolibc_cflags"] != builder.PICOLIBC_CFLAGS
    or profiles["profiles"]["multi"] != builder.picolibc_options("multi")
    or profiles["base_manifest_sha256"] != hashlib.sha256((shared / "manifest.json").read_bytes()).hexdigest()
):
    raise RuntimeError("Shared RISC-V libraries do not match this checkout")

# Locate the Linux-executable RISC-V compiler and the separate foreign-host installation.
native = shared / "install"
compiler = native / "bin/riscv-none-elf-gcc"
version = builder.output(compiler, "-dumpversion")
build = (builder.ROOT / "build" / ("cross-" + args.system)).resolve()
prefix = build / "install"

# Autoconf's build is this Linux machine, host is the package's OS/CPU,
# and target remains RISC-V. Confusing host with target rebuilds the wrong tools.
hosts = {
    "windows_amd64": "x86_64-w64-mingw32",
    "windows_x86": "i686-w64-mingw32",
    "windows_arm64": "aarch64-w64-mingw32",
    "linux_aarch64": "aarch64-linux-gnu",
    "darwin_x86_64": "x86_64-apple-darwin",
    "darwin_arm64": "aarch64-apple-darwin",
}
host = hosts[args.system]
macos = args.system.startswith("darwin_")
env = os.environ.copy()

# Use native GCC for build-time generators while assigning host compilers separately below.
env.update(CC_FOR_BUILD="gcc", CXX_FOR_BUILD="g++", CFLAGS="-O2 -g0 -std=gnu17", CXXFLAGS="-O2 -g0")
# Make the already-built RISC-V tools available to configure checks and target-data queries.
env["PATH"] = str(native / "bin") + os.pathsep + env["PATH"]

# These compilers run on Linux and produce the selected host's executables.
# GCC's target build tools remain the shared Linux-native RISC-V compiler.
if macos:

    # Select the supplied macOS SDK and stop before configuration if it is missing.
    sdk = Path(os.environ.get("CH32_MACOS_SDK", "/opt/MacOSX11.3.sdk"))

    if not sdk.is_dir():
        raise RuntimeError("The pinned cross-build image must supply the macOS SDK")

    # Libtool links the LTO plugin with -bundle. Zig ignores that driver flag
    # and tries to link an executable; Clang/LLD preserve Darwin bundle semantics.
    flags = ["--target=" + host, "-isysroot", str(sdk), "-mmacosx-version-min=11.0"]
    env["CC"] = shlex.join(["clang", *flags])

    # Use the Apple SDK's libc++ headers and system library, not Linux headers.
    env["CXX"] = shlex.join(["clang++", *flags, "-stdlib=libc++", "-nostdinc++", "-isystem", str(sdk / "usr/include/c++/v1")])
    # Use LLVM archive and Mach-O link tools that can operate on Apple objects from Linux.
    env["AR"], env["RANLIB"], env["NM"] = "llvm-ar", "llvm-ranlib", "llvm-nm"
    env["LD"] = "ld64.lld"
    env["STRIP"] = "llvm-strip"

    # Keep linker selection out of preprocessing: old Autoconf header probes
    # reject Clang's unused-argument warning as if the header were missing.
    env["LDFLAGS"] = "-fuse-ld=lld"

elif args.system == "windows_arm64":
    # Use LLVM-MinGW for ARM64 Windows executables and link its compiler runtimes statically.
    env.update(CC=host + "-clang", CXX=host + "-clang++", AR=host + "-ar", RANLIB=host + "-ranlib", NM=host + "-nm", LD=host + "-ld", STRIP=host + "-strip", OBJDUMP=host + "-objdump", WINDRES=host + "-windres", LDFLAGS="-static")

else:
    # For the other hosts, select each tool from the matching GNU cross-toolchain prefix.
    for variable, tool in (
        ("CC", "gcc"),
        ("CXX", "g++"),
        ("AR", "ar"),
        ("RANLIB", "ranlib"),
        ("NM", "nm"),
        ("LD", "ld"),
        ("STRIP", "strip"),
    ):
        env[variable] = host + "-" + tool

    # Require standalone host runtimes and inspect the result with this host's objdump.
    env["LDFLAGS"] = "-static"
    env["OBJDUMP"] = host + "-objdump"

# Keep all target tools bound to the Linux-executable RISC-V toolchain, not the foreign host tools.
for variable, tool in (("CC", "gcc"), ("CXX", "g++"), ("AR", "ar"), ("AS", "as"), ("LD", "ld"), ("NM", "nm"), ("RANLIB", "ranlib")):
    env[variable + "_FOR_TARGET"] = str(native / "bin" / ("riscv-none-elf-" + tool))

# Include the host compiler and this script in the resume identity: target
# libraries can match while previously configured host objects are incompatible.
manifest = {
    **base,
    "build_dir": str(build),
    "static_host": not macos,
    "standalone_host": True,
    "host": {
        "system": args.system,
        "triple": host,
        "cc": env["CC"],
        "cxx": env["CXX"],
        "compiler_version": builder.output(*shlex.split(env["CC"]), "--version"),
    },
    "shared_libraries_sha256": hashlib.sha256((shared / "profiles-manifest.json").read_bytes()).hexdigest(),
    "cross_script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
}

# Prepare private source clones with the common patch series and validated resume identity.
builder.prepare(build, manifest)

# Fetch GCC host-library prerequisites into the private patched source tree.
builder.run("sh", "contrib/download_prerequisites", "--no-isl", cwd=build / "src/gcc")

# Only install target data. Never copy Linux executables into a foreign package.
# Keep an inventory so host installation cannot silently replace target libraries.
inventory = {}

# Copy only target-runtime and compiler-support directories from the shared installation.
for relative in ("riscv-none-elf", f"lib/gcc/riscv-none-elf/{version}"):

    for path in sorted((native / relative).rglob("*")):
        
        name = path.relative_to(native)

        # Skip executable directories and non-files before assembling the target-only bundle.
        if "bin" in name.parts or not path.is_file():
            continue

        # Binutils regenerates these with this host build's library search paths.
        # They belong to the linker installation, not the shared runtime bundle.
        if name.is_relative_to("riscv-none-elf/lib/ldscripts"):
            continue

        # Within GCC's library tree, retain runtime objects, archives, headers, and specs only.
        if relative.startswith("lib/gcc") and not (
            path.suffix in (".a", ".o") or "include" in name.parts or "include-fixed" in name.parts or path.name == "specs"
        ):
            continue

        # Preserve each target file's relative layout and hash the bytes actually copied.
        destination = prefix / name

        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, destination)
        inventory[str(name)] = hashlib.sha256(destination.read_bytes()).hexdigest()

# Describe the Linux build machine, foreign executable host, and unchanged RISC-V target to Autoconf.
common = [
    f"--prefix={prefix}",
    "--build=x86_64-pc-linux-gnu",
    f"--host={host}",
    "--target=riscv-none-elf",
    "--disable-nls",
    "--disable-werror",
    "--disable-shared",
    "--without-zstd",
    "--with-included-gettext",
]

for component in ("binutils", "gcc"):
    # Give binutils and GCC separate host object directories and default make targets.
    obj = build / "obj" / component

    obj.mkdir(parents=True, exist_ok=True)
    options = ["--disable-gdb", "--disable-gdbserver", "--disable-sim", "--disable-gprofng"]
    targets, install = ["all"], ["install"]

    # Configure the same RISC-V ABI matrix while building only the foreign compiler and LTO plugin.
    if component == "gcc":
        options = [
            "--enable-languages=c,c++",
            "--disable-bootstrap",
            "--with-arch=rv32imac",
            "--with-abi=ilp32",
            "--with-newlib",
            "--with-picolibc",
            "--enable-multilib",
            f"--with-multilib-generator={builder.MULTILIB}",
            "--disable-threads",
            "--disable-libssp",
            "--disable-libquadmath",
            "--disable-libgomp",
            "--disable-libatomic",
            "--disable-analyzer",
            "--enable-checking=release",
            f"--with-build-time-tools={native / 'bin'}",
        ]

        # Crucially, no all-target-* or install-target-* goals here.
        targets = ["all-gcc", "all-lto-plugin"]  # Build host executables and the host LTO plugin only.
        install = ["install-gcc", "install-lto-plugin"]  # Preserve the shared target libraries already installed.

        if args.system == "windows_arm64":
            # LLD's PE linker cannot perform the relocatable (-r) link used to
            # merge GCC's UTF-8 resource object. Keep normal Windows code-page
            # behavior for this host until that resource build supports LLD.
            options.append("--disable-win32-utf8-manifest")  # LLD cannot perform the required PE relocatable link.

    # Resume configured host objects only after builder.prepare() accepted their manifest.
    if not (obj / "Makefile").exists():
        builder.run(build / "src" / component / "configure", *common, *options, cwd=obj, env=env)

    # Apply Libtool's fully static flag only to binutils on hosts that support static runtimes.
    link = ["AM_LDFLAGS=-all-static"] if not macos and component == "binutils" else []

    # Compile and install the foreign host tools using the requested parallelism.
    builder.run("make", f"-j{args.jobs}", *link, *targets, cwd=obj, env=env)
    builder.run("make", f"-j{args.jobs}", *link, *install, cwd=obj, env=env)

# Host installation is allowed to add executables, but must preserve every
# copied runtime/header byte. Check before packaging can trim the install tree.
for name, checksum in inventory.items():
    if hashlib.sha256((prefix / name).read_bytes()).hexdigest() != checksum:
        raise RuntimeError(f"Host installation changed shared target data: {name}")

# Attach the reused profile record to this host build while retaining the donor manifest hash.
profiles["base_manifest_sha256"] = hashlib.sha256((build / "manifest.json").read_bytes()).hexdigest()
profiles["reused_from"] = manifest["shared_libraries_sha256"]

# Persist both profile provenance and the exact reused target-file inventory for packaging.
(build / "profiles-manifest.json").write_text(json.dumps(profiles, indent=2) + "\n")
(build / "reused-profile-files.json").write_text(json.dumps(inventory, indent=2) + "\n")

# Verification uses Linux tools that understand the foreign executable formats.
# Keep Mach-O signatures from the Mach-O linker intact; native tests verify execution.
env["CH32_CROSS_HOST"] = args.system

# Validate the foreign executable formats and produce this host's release archive.
builder.run(sys.executable, "scripts/package_static.py", "--build-dir", build, "--system", args.system, "--version", args.version, env=env)
