#!/usr/bin/env python3
"""Validate and package a completed standalone picolibc toolchain for PlatformIO."""

import argparse
import json
import os
from pathlib import Path
import shutil
import tarfile
import tempfile

from compress_archive import compress_tar

from host_platform import SYSTEMS, native_system, verify, strip_host

ROOT = Path(__file__).resolve().parents[1]


def main():
    """Validate, trim, and archive a completed build for one PlatformIO host."""

    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument(
        "--build-dir", type=Path, default=ROOT / "build/picolibc-static"
    )
    parser.add_argument("--output", type=Path, default=ROOT / "build/releases")
    parser.add_argument("--system", choices=SYSTEMS, default=native_system())
    parser.add_argument(
        "--version", default="16.2.0", help="PlatformIO package version"
    )
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 1)

    args = parser.parse_args()

    if args.jobs < 1:
        parser.error("jobs must be positive")

    # Require a complete standalone build before removing development-only files.
    build = args.build_dir.resolve()

    # Packaging deliberately trims this install tree in place. Object/source
    # trees remain available, but removed maintenance utilities need reinstalling
    # if the directory is later used for compiler development.
    prefix = build / "install"

    base = json.loads((build / "manifest.json").read_text())

    if "compiler_matrix" not in base:
        raise RuntimeError("Rebuild using compiler_matrix.json before packaging")

    if (
        not (base.get("static_host") or base.get("standalone_host"))
        or base.get("libc") != "picolibc"
    ):
        raise RuntimeError("Requires a standalone picolibc build")

    if not (build / "profiles-manifest.json").is_file():
        raise RuntimeError("Build both library profiles before packaging")

    # GCC maintenance helpers fix host system headers or run simulator tests;
    # none participates in compiling bare-metal applications. Omit those
    # interpreter-based development helpers from this standalone package.
    for directory in ("bin", "libexec"):
        for path in (prefix / directory).rglob("*"):
            if path.is_file() and not path.is_symlink():
                with path.open("rb") as stream:
                    script = stream.read(2) == b"#!"

                if script:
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

                    path.unlink()

    # Release-only reductions: retain target libraries and their debug info.
    for suffix in ("", ".exe"):
        (prefix / ("bin/riscv-none-elf-lto-dump" + suffix)).unlink(missing_ok=True)

    for directory in ("share/man", "share/info"):

        path = prefix / directory

        if path.is_symlink():
            path.unlink()
        elif path.exists():
            shutil.rmtree(path)

    # Strip only validated host binaries; target-library debug data stays intact.
    files = verify(prefix, args.system)

    for path in sorted(files):
        strip_host(path, args.system)

    # PlatformIO metadata identifies the host, while manifests pin build inputs.
    package = {
        "name": "toolchain-riscv",
        "version": args.version,
        "description": f"GCC 16.2.0 standalone {args.system} CH32 toolchain with single/multi picolibc",
        "system": [args.system],
    }

    (prefix / "package.json").write_text(json.dumps(package, indent=2) + "\n")

    metadata = prefix / "share/ch32-toolchain"

    metadata.mkdir(parents=True, exist_ok=True)

    (metadata / "targets.json").unlink(missing_ok=True)

    (metadata / "compiler_matrix.json").write_text(
        json.dumps(base["compiler_matrix"], indent=2) + "\n"
    )

    for path in (build / "manifest.json", build / "profiles-manifest.json"):
        shutil.copy2(path, metadata / path.name)

    if (build / "reused-profile-files.json").exists():
        shutil.copy2(
            build / "reused-profile-files.json", metadata / "reused-profile-files.json"
        )

    shutil.copy2(ROOT / "README.md", metadata / "README.md")

    # Ship source licenses even though manuals and other development files are omitted.
    for component in ("gcc", "binutils", "picolibc"):

        licenses = metadata / "licenses" / component

        licenses.mkdir(parents=True, exist_ok=True)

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
    with tempfile.TemporaryDirectory(
        prefix="package-tar-", dir=args.output
    ) as directory:

        source = Path(directory) / "payload.tar"

        with tarfile.open(
            source, "w", dereference=args.system == "windows_amd64"
        ) as tar:
            for path in sorted(prefix.iterdir()):
                tar.add(path, arcname=path.name)

        compress_tar(source, archive, args.jobs)


if __name__ == "__main__":
    main()
