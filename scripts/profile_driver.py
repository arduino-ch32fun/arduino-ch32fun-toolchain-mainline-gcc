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

# Reject direct or unexpected invocation because the launcher name determines the language.
if name not in ("riscv-none-elf-gcc", "riscv-none-elf-g++"):
    sys.exit("Use the riscv-none-elf-gcc-multi or riscv-none-elf-g++-multi launcher")

# Locate the real compiler and multi-profile libraries relative to the relocated launcher.
compiler = bindir / name

profile = bindir.parent / "riscv-none-elf/picolibc/multi"

# Preserve the original compiler arguments for the final execution.
args = sys.argv[1:]


def expand_response(arguments, depth=0):
    """Expand response files for profile selection while bounding recursive includes."""

    # Bound recursive @file expansion so a cycle cannot recurse indefinitely.
    if depth > 16:
        sys.exit("Response files nested too deeply")

    # Build an inspection-only argument list with nested response files expanded in order.
    result = []

    for argument in arguments:
        # Read @file contents using shell-style quoting; ordinary arguments pass through unchanged.
        if argument.startswith("@"):
            result.extend(expand_response(shlex.split(Path(argument[1:]).read_text()), depth + 1))
        else:
            result.append(argument)

    return result


# Informational queries pass through without requiring installed profile libraries.
# Expand only to inspect options. Forward the original arguments to GCC so
# GCC retains responsibility for response-file processing during compilation.
expanded = expand_response(args)

if any(arg in ("--version", "--help", "-dumpversion", "-dumpfullversion", "-dumpmachine", "-print-multi-lib", "-print-multi-directory", "-print-multi-os-directory",) or arg.startswith("--help=") for arg in expanded):
    os.execv(str(compiler), [str(compiler), *args])

# Other print options take precedence over -print-multi-directory in GCC.
query = [
    arg
    for arg in expanded
    if not arg.startswith(("-print-", "--print-", "-dump", "--dump"))
    and arg not in ("-v", "-###")
]

# Ask the selected compiler to resolve the caller's architecture and ABI to a library directory.
result = subprocess.run([str(compiler), *query, "-print-multi-directory"], stdout=subprocess.PIPE, text=True)

# Propagate an invalid compiler option instead of selecting a fallback profile.
if result.returncode:
    sys.exit(result.returncode)

# Reject empty or escaping directory names before using the compiler response as a path.
multilib = result.stdout.strip()

if not multilib or Path(multilib).is_absolute() or ".." in Path(multilib).parts:
    sys.exit("Cannot determine target multilib")

# Do not let a missing multi variant silently fall back to single-thread libraries.
libdir = profile / "lib" / multilib

if not (libdir / "libc.a").is_file():
    sys.exit("Missing multi-profile libraries; run build.py profiles first")

# GCC appends the selected multilib to -B, so pass the profile library root.
extra = ["-B" + str(profile / "lib") + "/"]

# Override the single-profile C++ headers unless the caller explicitly disabled standard headers.
if name.endswith("g++") and "-nostdinc++" not in expanded:
    
    version = subprocess.check_output([str(compiler), "-dumpversion"], text=True).strip()

    # Match the compiler version and selected multilib when constructing C++ include paths.
    includes = profile / "include/c++" / version
    extra += ["-nostdinc++"]

    # Search common C++ wrappers, ABI-specific configuration, then compatibility headers.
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
