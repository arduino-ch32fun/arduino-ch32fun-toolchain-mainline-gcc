#!/usr/bin/env python3
"""Select matching multi-profile headers/libraries using the shared compiler."""

import os
from pathlib import Path
import subprocess
import shlex
import sys

# Resolve the directory, not the executable symlink: its name selects C/C++.
bindir = Path(sys.argv[0]).absolute().parent.resolve()

name = Path(sys.argv[0]).name.removesuffix("-multi")

if name not in ("riscv-none-elf-gcc", "riscv-none-elf-g++"):
    sys.exit("Use the riscv-none-elf-gcc-multi or riscv-none-elf-g++-multi launcher")

compiler = bindir / name

profile = bindir.parent / "riscv-none-elf/picolibc/multi"

args = sys.argv[1:]


def expand_response(arguments, depth=0):
    """Expand response files for profile selection while bounding recursive includes."""

    if depth > 16:
        sys.exit("Response files nested too deeply")

    result = []

    for argument in arguments:
        if argument.startswith("@"):
            result.extend(
                expand_response(shlex.split(Path(argument[1:]).read_text()), depth + 1)
            )
        else:
            result.append(argument)

    return result


# Informational queries pass through without requiring installed profile libraries.
# Expand only to inspect options. Forward the original arguments to GCC so
# GCC retains responsibility for response-file processing during compilation.
expanded = expand_response(args)

if any(
    arg
    in (
        "--version",
        "--help",
        "-dumpversion",
        "-dumpfullversion",
        "-dumpmachine",
        "-print-multi-lib",
        "-print-multi-directory",
        "-print-multi-os-directory",
    )
    or arg.startswith("--help=")
    for arg in expanded
):
    os.execv(str(compiler), [str(compiler), *args])

# Other print options take precedence over -print-multi-directory in GCC.
query = [
    arg
    for arg in expanded
    if not arg.startswith(("-print-", "--print-", "-dump", "--dump"))
    and arg not in ("-v", "-###")
]

result = subprocess.run(
    [str(compiler), *query, "-print-multi-directory"], stdout=subprocess.PIPE, text=True
)

if result.returncode:
    sys.exit(result.returncode)

multilib = result.stdout.strip()

if not multilib or Path(multilib).is_absolute() or ".." in Path(multilib).parts:
    sys.exit("Cannot determine target multilib")

# Do not let a missing multi variant silently fall back to single-thread libraries.
libdir = profile / "lib" / multilib

if not (libdir / "libc.a").is_file():
    sys.exit("Missing multi-profile libraries; run build.py profiles first")

# GCC appends the selected multilib to -B, so pass the profile library root.
extra = ["-B" + str(profile / "lib") + "/"]

if name.endswith("g++") and "-nostdinc++" not in expanded:
    version = subprocess.check_output(
        [str(compiler), "-dumpversion"], text=True
    ).strip()

    includes = profile / "include/c++" / version

    extra += ["-nostdinc++"]

    for path in (
        includes,
        includes / "riscv-none-elf" / multilib,
        includes / "backward",
    ):
        extra += ["-isystem", str(path)]

# C headers must follow C++ wrappers so #include_next stays in this profile.
extra += ["-isystem", str(profile / "include")]

# Replace the launcher process so callers observe the compiler exit status
# and signals directly, without an extra Python subprocess supervising it.
os.execv(str(compiler), [str(compiler), *extra, *args])
