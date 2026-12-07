#!/usr/bin/env python3
"""Extract and exercise a release on its native OS, with no build tools on PATH."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile


def smoke(archive, system, temporary_root=None):
    """Run packaged host tools through C/C++/LTO links for every required variant."""

    # Check transport integrity before extracting or running any package contents.
    checksum = archive.with_name(archive.name + ".sha256").read_text().split()[0]

    with archive.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()

    if actual != checksum:
        raise RuntimeError("Archive checksum mismatch")

    # Avoid a Windows username/TEMP path containing spaces (GCC LTO limitation).
    with tempfile.TemporaryDirectory(prefix="release-test-", dir=temporary_root or archive.parent) as temporary:

        root = Path(temporary).resolve()
        prefix = root / "relocated"

        # Extract under a new location so original build-tree paths cannot satisfy the test.
        prefix.mkdir()

        # Unpack using the data filter before invoking any packaged tool.
        with tarfile.open(archive) as tar:
            tar.extractall(prefix, filter="data")

        # Test the package's own matrix so the checks match the delivered libraries.
        package = json.loads((prefix / "package.json").read_text())

        # Reject a mislabeled or incorrectly downloaded host package before running it.
        if package["system"] != [system]:
            raise RuntimeError("PlatformIO system does not match runner")

        # Read the shipped target matrix and start with a copy of the runner environment.
        rows = json.loads((prefix / "share/ch32-toolchain/compiler_matrix.json").read_text())["profiles"]
        env = os.environ.copy()

        # Execute compilers directly. No Python, MSYS2, Homebrew, or builder
        # compiler directories are visible to compiler subprocesses.
        if os.name == "nt":
            # os.environ.copy() is a plain dict; Windows stores its keys uppercase.
            env["PATH"] = str(Path(env["SYSTEMROOT"]) / "System32")
        else:
            env["PATH"] = "/usr/bin:/bin"

        # Remove compiler and loader overrides that could hide missing packaged files.
        for key in (
            "GCC_EXEC_PREFIX",
            "COMPILER_PATH",
            "LIBRARY_PATH",
            "CPATH",
            "CPLUS_INCLUDE_PATH",
            "C_INCLUDE_PATH",
            "LD_LIBRARY_PATH",
            "DYLD_LIBRARY_PATH",
        ):
            env.pop(key, None)

        # Invoke tools by absolute path; no build-tree compiler may satisfy a test.
        suffix = ".exe" if system.startswith("windows_") else ""

        def tool(name, *args):
            """Run a packaged executable with the sanitized host environment."""

            # Capture tool output and propagate any compile or link failure to the CI job.
            return subprocess.check_output([str(prefix / ("bin/riscv-none-elf-" + name + suffix)), *map(str, args),], env=env, text=True,).strip()

        # Everything below invokes the extracted compiler by absolute path.
        # A successful build-tree compiler must not mask a broken release layout.
        # Query the relocated compiler for the version used in its C++ header layout.
        version = tool("gcc", "-dumpversion")

        # C and C++ translation units exercise both language drivers and the linker.
        c_source = root / "answer.c"

        c_source.write_text("int answer(void) { return 42; }\n")
        cpp_source = root / "main.cpp"

        cpp_source.write_text('#include <cstdio>\nextern "C" int answer(void);\nint main() { std::printf("%d", answer()); return 0; }\n')
        # Count successful target/profile combinations for the final coverage report.
        count = 0

        for row in rows:

            # Exercise size optimization and fat LTO for this matrix row's exact architecture and ABI.
            flags = [
                f"-march={row['march']}",
                f"-mabi={row['mabi']}",
                "-Oz",
                "-flto",
                "-ffat-lto-objects",
            ]

            # GCC owns the mapping from architecture spelling to library paths;
            # extension canonicalization means the matrix text is not a directory.
            multilib = tool("gcc", *flags, "-print-multi-directory")

            # Detect a missing non-default multilib instead of accidentally testing the default libraries.
            if row["march"] != "rv32imac" and multilib == ".":
                raise RuntimeError(f"Missing multilib: {row['march']}")

            for profile in ("single", "multi"):
                # Run only the profile combinations explicitly required by the shipped matrix.
                if not row[f"{profile}_thread_required"]:
                    continue

                # The multi profile shares the compiler but supplies its own headers/libc.
                common, headers = [], []

                # Redirect the shared compiler to the multi-profile C/C++ headers and runtime library root.
                if profile == "multi":

                    directory = prefix / "riscv-none-elf/picolibc/multi"
                    common = ["-B" + str(directory / "lib") + "/"]
                    include = directory / "include/c++" / version

                    headers = [
                        "-nostdinc++",
                        "-isystem",
                        include,
                        "-isystem",
                        include / "riscv-none-elf" / multilib,
                        "-isystem",
                        include / "backward",
                    ]

                    headers += ["-isystem", directory / "include"]
                    common += ["-isystem", directory / "include"]

                # Reuse temporary filenames across combinations; every compile overwrites the preceding objects.
                c_object = root / "answer.o"
                cpp_object = root / "main.o"
                library = root / "libanswer.a"
                elf = root / "app.elf"

                # Compile C and C++ separately so both packaged language drivers and header sets are exercised.
                tool("gcc", *flags, *common, "-c", c_source, "-o", c_object)
                tool("g++", *flags, *headers, *common, "-c", cpp_source, "-o", cpp_object)

                # Link against dummyhost stubs so this bare-metal probe needs no board-specific implementation.
                tool("g++", *flags, *common, "--oslib=dummyhost", cpp_object, c_object, "-o", elf)

                # Repeat the link through an archive to cover the fat-LTO fallback.
                # Start a fresh archive so no object from a previous target/profile can survive in the link.
                library.unlink(missing_ok=True)
                tool("gcc-ar", "rcs", library, c_object)
                tool("gcc-ranlib", library)

                # Link through the archive to exercise the packaged GCC archive helpers and LTO integration.
                tool("g++", *flags, *common, "--oslib=dummyhost", cpp_object, library, "-o", elf)

                # These are compile/link checks, not execution on a RISC-V CPU.
                # Hardware behavior needs separate board tests.
                if elf.read_bytes()[:4] != b"\x7fELF":
                    raise RuntimeError("Target link did not produce ELF")

                print(f"PASS {system} {row['id']} {profile}: C/C++/LTO/archive link", flush=True)

                count += 1

        print(f"Passed {count} target/profile combinations from relocated archive.", flush=True)


if __name__ == "__main__":
    # Accept either one explicit archive or a directory containing one downloaded artifact.
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--archive", type=Path)
    source.add_argument("--directory", type=Path, help="Directory containing one downloaded package")
    parser.add_argument("--system", required=True)
    parser.add_argument("--temporary-root", type=Path, help="Short directory for Windows relocation tests")

    args = parser.parse_args()

    if args.directory is not None:
        # A Docker bind mount can exist but point at an empty host directory.
        # Distinguish that from a successfully located package before testing it.
        if not args.directory.is_dir():
            parser.error(f"Package directory is missing or inaccessible: {args.directory}. " "Check the shared-cache mount on this runner's Docker host.")

        # Require exactly one archive so stale or ambiguous downloads cannot select the wrong package.
        archives = list(args.directory.glob("*.tar.gz"))

        if len(archives) != 1:
            parser.error(f"Expected one package in {args.directory}, found {len(archives)}")

        # Use the sole discovered archive for the same checksum and relocation checks as an explicit path.
        args.archive = archives[0]

    # Do not resolve the archive's filesystem identity: Windows virtiofs can
    # read G: files but reject GetFinalPathNameByHandle (WinError 1005).
    # An absolute lexical path is sufficient; extraction stays on local storage.

    # Native Windows runners can have deeply nested job workspaces. Keep the
    # relocated package short without requiring Bash or MSYS2 to run the test.
    if os.name == "nt" and args.temporary_root is None:

        with tempfile.TemporaryDirectory(prefix="ch32-test-", dir=os.environ["SystemDrive"] + "/") as short:
            # Run the full native smoke test from the short Windows extraction directory.
            smoke(args.archive.absolute(), args.system, Path(short))
            
    else:
        # Use the requested extraction location or the normal archive-local temporary directory.
        smoke(args.archive.absolute(), args.system, args.temporary_root)
