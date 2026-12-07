#!/usr/bin/env python3
"""Validate and package a completed standalone picolibc toolchain for PlatformIO."""

import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tarfile
import tempfile

from compress_archive import compress_tar

from host_platform import SYSTEMS, native_system, verify

# Locate repository metadata independently of the directory used to invoke packaging.
ROOT = Path(__file__).resolve().parents[1]


def main():
    """Validate, trim, and archive a completed build for one PlatformIO host."""

    # Accept the completed build, destination host, package version, and compression job limit.
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--build-dir", type=Path, default=ROOT / "build/picolibc-static")
    parser.add_argument("--output", type=Path, default=ROOT / "build/releases")
    parser.add_argument("--system", choices=SYSTEMS, default=native_system())
    parser.add_argument("--version", default="16.2.0", help="PlatformIO package version")
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 1)
    args = parser.parse_args()

    # Reject an invalid compression limit before trimming any installed files.
    if args.jobs < 1:
        parser.error("jobs must be positive")

    # Require a complete standalone build before removing development-only files.
    build = args.build_dir.resolve()

    # Packaging deliberately trims this install tree in place. Object/source
    # trees remain available, but removed maintenance utilities need reinstalling
    # if the directory is later used for compiler development.
    prefix = build / "install"
    base = json.loads((build / "manifest.json").read_text())

    # Require the matrix needed by downstream package smoke tests.
    if "compiler_matrix" not in base:
        raise RuntimeError("Rebuild using compiler_matrix.json before packaging")

    # Only package installations built with the standalone dependency policy and picolibc.
    if (
        not (base.get("static_host") or base.get("standalone_host"))
        or base.get("libc") != "picolibc"
    ):
        raise RuntimeError("Requires a standalone picolibc build")

    # Require the additional profile stage before publishing a package advertising both profiles.
    if not (build / "profiles-manifest.json").is_file():
        raise RuntimeError("Build both library profiles before packaging")

    # GCC maintenance helpers fix host system headers or run simulator tests;
    # none participates in compiling bare-metal applications. Omit those
    # interpreter-based development helpers from this standalone package.
    for directory in ("bin", "libexec"):

        for path in (prefix / directory).rglob("*"):
            
            if path.is_file() and not path.is_symlink():
                # Inspect file contents for a shebang; executable naming alone does not identify scripts.
                with path.open("rb") as stream:
                    script = stream.read(2) == b"#!"

                if script:
                    # Stop on an unknown helper rather than silently removing a potentially required tool.
                    if path.name not in (
                        "fixinc.sh",
                        "mkheaders",
                        "mkheaders.conf",
                        "install-tools",
                        "mkinstalldirs",
                        "test-installation",
                        "riscv-none-elf-gdb-add-index",
                    ):
                        raise RuntimeError(f"Unexpected script in package: {path}")

                    # Remove only the recognized development helper after checking its name.
                    path.unlink()

    # Release-only reductions: retain target libraries and their debug info.
    for suffix in ("", ".exe"):
        (prefix / ("bin/riscv-none-elf-lto-dump" + suffix)).unlink(missing_ok=True)

    # Remove manuals from release packages without following a documentation-directory symlink.
    for directory in ("share/man", "share/info"):

        path = prefix / directory

        if path.is_symlink():
            path.unlink()
        elif path.exists():
            shutil.rmtree(path)

    # Strip only validated host binaries; target-library debug data stays intact.
    files = verify(prefix, args.system)

    for path in sorted(files):
        if args.system.startswith("darwin_") and os.environ.get("CH32_CROSS_HOST"):
            # Stripping would invalidate the ad-hoc signature emitted by the linker.
            # Cross-built macOS tools already use -g0; preserve their signed image.
            continue

        # Strip native macOS tools and renew their ad-hoc signature after changing executable bytes.
        if args.system.startswith("darwin_"):
            subprocess.run(["strip", "-S", "-x", str(path)], check=True)
            subprocess.run(["codesign", "--force", "--sign", "-", str(path)], check=True)
        else:
            # Use the configured host strip tool so foreign binaries are handled by the correct toolchain.
            subprocess.run([*shlex.split(os.environ.get("STRIP", "strip")), "--strip-all", str(path)], check=True)

    # PlatformIO metadata identifies the host, while manifests pin build inputs.
    package = {
        "name": "toolchain-riscv",
        "version": args.version,
        "description": f"GCC 16.2.0 standalone {args.system} CH32 toolchain with single/multi picolibc",
        "system": [args.system],
    }

    # Write the package identity consumed by PlatformIO and native release validation.
    (prefix / "package.json").write_text(json.dumps(package, indent=2) + "\n")
    metadata = prefix / "share/ch32-toolchain"

    # Create the provenance directory and retire the superseded targets.json representation.
    metadata.mkdir(parents=True, exist_ok=True)
    (metadata / "targets.json").unlink(missing_ok=True)

    # Ship the exact build matrix so relocated tests use the variants this package contains.
    (metadata / "compiler_matrix.json").write_text(json.dumps(base["compiler_matrix"], indent=2) + "\n")

    # Include both build input records for diagnosing or reproducing a released package.
    for path in (build / "manifest.json", build / "profiles-manifest.json"):
        shutil.copy2(path, metadata / path.name)

    # Include the donor-file inventory when target libraries were copied from another build.
    if (build / "reused-profile-files.json").exists():
        shutil.copy2(build / "reused-profile-files.json", metadata / "reused-profile-files.json")

    # Include usage documentation alongside the build provenance.
    shutil.copy2(ROOT / "README.md", metadata / "README.md")

    # Ship source licenses even though manuals and other development files are omitted.
    for component in ("gcc", "binutils", "picolibc"):

        # Keep licenses grouped by source component to make their ownership clear.
        licenses = metadata / "licenses" / component

        licenses.mkdir(parents=True, exist_ok=True)

        # Copy each component's top-level license files without pulling in the source tree.
        for pattern in ("COPYING*", "COPYRIGHT*", "LICENSE*"):
            for source in (build / "src" / component).glob(pattern):
                if source.is_file():
                    shutil.copy2(source, licenses / source.name)

    # Windows archives contain real files so installation needs no symlink privileges.
    args.output.mkdir(parents=True, exist_ok=True)

    archive = (
        args.output
        / f"toolchain-riscv-{args.version}-picolibc-static-{args.system}.tar.gz"
    )

    # Archive entries start at the toolchain root, matching PlatformIO extraction
    # and smoke-release.py; do not add an extra version-named parent directory.
    with tempfile.TemporaryDirectory(prefix="package-tar-", dir=args.output) as directory:

        source = Path(directory) / "payload.tar"

        with tarfile.open(source, "w", dereference=args.system.startswith("windows_")) as tar:
            for path in sorted(prefix.iterdir()):
                tar.add(path, arcname=path.name)

        # Compress the staged tar and publish its checksum only after payload verification.
        compress_tar(source, archive, args.jobs)


# Run packaging only for direct invocation, allowing helper imports without side effects.
if __name__ == "__main__":
    main()
