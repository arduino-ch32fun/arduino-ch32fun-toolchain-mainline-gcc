#!/usr/bin/env python3
"""Validate the installed picolibc profile and C/C++ links (not execution)."""

import argparse
from pathlib import Path
import subprocess
import tempfile
import shlex
import unittest

import verify_libraries as libraries
from matrix import TARGETS, profile_targets


class PicolibcTests(libraries.LibraryTests):
    """Extend common runtime link checks with picolibc configuration and profile
    contracts, including the headers selected by direct caller flags."""

    # Upstream dummyhost is a link-test backend, not a board implementation.
    profile = "single"
    link_options = ("--oslib=dummyhost",)

    # Picolibc keeps math in libc; libm is an empty compatibility archive.
    archive_libraries = (
        "libc.a",
        "libstdc++.a",
        "libsupc++.a",
        "libgcc.a",
        "libdummyhost.a",
        "crt0.o",
    )

    # Default to development launchers; standalone validation enables direct caller flags.
    direct_profile = False

    def tool(self, name, *args):

        # Use ordinary shared tools unless this is a direct-flag multi-profile compiler invocation.
        if not (
            self.direct_profile and self.profile == "multi" and name in ("gcc", "g++")
        ):
            return super().tool(name, *args)

        # The caller supplies profile flags directly; no installed launcher.
        expanded = []

        # Inspect response-file contents to recover the ISA/ABI without changing arguments forwarded to the compiler.
        for arg in map(str, args):
            expanded.extend(shlex.split(Path(arg[1:]).read_text()) if arg.startswith("@") else [arg])

        # Extract target-selection flags and use the underlying shared compiler for multilib queries.
        flags = [arg for arg in expanded if arg.startswith(("-march=", "-mabi="))]
        compiler = libraries.PREFIX / "bin/riscv-none-elf-gcc"

        # Ask GCC for its canonical directory so extension spelling cannot select the wrong C++ headers.
        multilib = subprocess.check_output([str(compiler), *flags, "-print-multi-directory"], text=True).strip()

        # Select the multi-profile library root; GCC itself appends the chosen multilib to -B.
        profile = libraries.PREFIX / "riscv-none-elf/picolibc/multi"
        extra = ["-B" + str(profile / "lib") + "/"]

        # Override default C++ headers only when the caller has not explicitly disabled them.
        if name == "g++" and "-nostdinc++" not in expanded:
            version = subprocess.check_output([str(compiler), "-dumpversion"], text=True).strip()

            # Locate the versioned C++ include root matching this installed compiler.
            headers = profile / "include/c++" / version

            extra.append("-nostdinc++")

            # Search shared C++ wrappers, ABI-specific configuration, and backward-compatibility headers in order.
            for directory in (
                headers,
                headers / "riscv-none-elf" / multilib,
                headers / "backward",
            ):
                extra.extend(("-isystem", str(directory)))

        # Place multi-profile C headers after C++ wrappers so include_next resolves within the same profile.
        extra.extend(("-isystem", str(profile / "include")))

        # Run the real compiler with explicit profile selection and the caller's original arguments.
        return super().tool(name, *extra, *args)

    def test_libc_configuration_and_objects(self):

        # List libc features deliberately omitted by the small-runtime policy.
        disabled = (
            "__MB_CAPABLE",
            "__MB_EXTENDED_CHARSETS_ALL",
            "__ATOMIC_UNGETC",
            "__IO_C99_FORMATS",
            "__IO_LONG_LONG",
            "__IO_LONG_DOUBLE",
            "__IO_POS_ARGS",
            "__IO_WCHAR",
            "__STDIO_EXIT_FLUSH",
            "__FAST_BUFIO",
            "_ATEXIT_DYNAMIC_ALLOC",
            "__FSEEK_OPTIMIZATION",
            "__FVWRITE_IN_STREAMIO",
            "__UNBUF_STREAM_OPT",
        )

        # Keep the profile-dependent TLS and stdio-locking features separate from common size settings.
        threading = (
            "__THREAD_LOCAL_STORAGE",
            "__THREAD_LOCAL_STORAGE_API",
            "__STDIO_LOCKING",
        )

        # Both profiles must use tiny stdio and favor code size.
        enabled = ("__TINY_STDIO", "__PREFER_SIZE_OVER_SPEED")

        # Invert only the single-thread/TLS/locking expectations for the requested profile.
        if self.profile == "multi":
            enabled += threading
            disabled += ("__SINGLE_THREAD",)
        else:
            enabled += ("__SINGLE_THREAD",)
            disabled += threading

        # Keep header probes and extracted archive members in temporary storage.
        with tempfile.TemporaryDirectory() as temporary:

            # Create a preprocessing probe that exposes libc configuration and exit-table limits.
            directory = Path(temporary)
            source = directory / "profile.c"

            # Include installed picolibc and limit headers so assertions observe shipped configuration.
            source.write_text("#include <picolibc.h>\n#include <limits.h>\n#include <sys/syslimits.h>\n")

            # Verify configuration and actual libc objects for every variant in the selected profile.
            for arch, abi in TARGETS:

                with self.subTest(arch=arch):

                    # Use matching ISA/ABI flags for preprocessing and library-path queries.
                    options = [f"-march={arch}", f"-mabi={abi}"]
                    macros = self.tool("gcc", *options, "-dM", "-E", source)

                    # Require the pinned picolibc version before checking feature-policy macros.
                    self.assertRegex(macros, r'(?m)^#define __PICOLIBC_VERSION__ "1\.8\.12"$')

                    # Every feature required by this profile must be defined in the installed headers.
                    for macro in enabled:
                        self.assertRegex(macros, rf"(?m)^#define {macro}(?: |$)")

                    # Require integer formatted-I/O defaults and the fixed-size exit-registration table.
                    self.assertRegex(macros, r"(?m)^#define __IO_DEFAULT 'i'$")
                    self.assertRegex(macros, r"(?m)^#define ATEXIT_MAX 32$")

                    # No omitted size/threading feature may be enabled by the shipped headers.
                    for macro in disabled:
                        self.assertNotRegex(macros, rf"(?m)^#define {macro}(?: |$)")

                    # Locate the libc archive selected by the same compiler flags used for the header probe.
                    library = Path(self.tool("gcc", *options, "-print-file-name=libc.a").strip())

                    # Inspect compiled symbols so configuration headers alone cannot mask a mismatched library.
                    symbols = self.tool("nm", "--defined-only", library)

                    # Require picolibc's allocator state and exclude the unrelated Newlib reentrancy object.
                    self.assertIn(" B __malloc_free_list", symbols)
                    self.assertNotIn(" _impure_ptr", symbols)
                    # Inspect section layout to verify function splitting and profile-dependent TLS storage.
                    sections = self.tool("readelf", "-SW", library)

                    # Allocator functions should have their own section for dead-code elimination.
                    self.assertTrue(".text.malloc" in sections)

                    # Multi libraries must contain TLS sections and initialization/locking entry points.
                    if self.profile == "multi":
                        self.assertRegex(sections, r"\.(?:tdata|tbss)(?:\.|\s)")

                        # Require the TLS and recursive-lock support functions needed by multi-thread callers.
                        for symbol in (
                            "_init_tls",
                            "_set_tls",
                            "__retarget_lock_acquire_recursive",
                        ):
                            self.assertIn(symbol, symbols)
                    else:
                        # Single-thread libc must not introduce TLS sections.
                        self.assertNotRegex(sections, r"\.(?:tdata|tbss)(?:\.|\s)")

                    # The fixed exit table must not depend on heap allocation.
                    members = self.tool("ar", "t", library).splitlines()
                    member = next(name for name in members if "exitprocs.c.o" in name)

                    # Extract the exit-registration object so its own dependencies can be checked in isolation.
                    result = subprocess.run([str(libraries.BINUTILS / "bin/riscv-none-elf-ar"), "x", str(library), member,], cwd=directory, capture_output=True, text=True)

                    # Require extraction success before inspecting that member's unresolved references.
                    self.assertEqual(result.returncode, 0, result.stderr)
                    # Read only the extracted exit-table member's external dependencies.
                    undefined = self.tool("nm", "-u", directory / member)

                    # The fixed exit table must require none of the heap allocation/free routines.
                    self.assertNotRegex(undefined, r"\b(?:malloc|calloc|realloc|free)\b")

    def test_threading_contract(self):

        # Compile header-level and archive-level threading probes in a disposable workspace.
        with tempfile.TemporaryDirectory() as temporary:

            # Prepare a probe whose address-of-errno operation exposes the selected storage model.
            directory = Path(temporary)
            source = directory / "tls.c"

            # Force errno address generation so TLS relocations can be inspected directly.
            source.write_text("#include <errno.h>\nint *error_address(void) { return &errno; }\n")

            # Build a multi-thread caller that explicitly initializes TLS and exercises locked stdio.
            main = directory / "main.c"

            # Reference TLS setup, allocator, errno, and file-lock APIs in one linkable probe.
            main.write_text("#include <picotls.h>\n#include <stdlib.h>\n#include <stdio.h>\n" "extern int *error_address(void);\n" "int main(void) { void *tls = malloc(_tls_size()); " "_init_tls(tls); _set_tls(tls); *error_address() = 7; " 'flockfile(stdout); printf("%d", *error_address()); ' "funlockfile(stdout); return 0; }\n")

            # Use the test lock-hook implementation to satisfy and observe the retargetable locking contract.
            fixture = Path(__file__).parent / "fixtures/picolibc-locks.c"

            # Repeat the threading contract checks for every architecture shipped in this profile.
            for arch, abi in TARGETS:

                with self.subTest(arch=arch, profile=self.profile):

                    # Use consistent ISA/ABI and size settings for object generation and linking.
                    options = [f"-march={arch}", f"-mabi={abi}", "-Oz"]
                    obj = directory / "tls.o"

                    # Compile errno access and inspect whether the object uses thread-pointer-relative relocations.
                    self.tool("gcc", *options, "-c", source, "-o", obj)
                    relocations = self.tool("readelf", "-rW", obj)

                    # Only the multi-profile headers may generate TLS access for errno.
                    self.assertEqual("R_RISCV_TPREL" in relocations, self.profile == "multi")

                    # Locate the actual selected libc before checking its allocator and stdio objects.
                    archive = Path(self.tool("gcc", *options, "-print-file-name=libc.a").strip())

                    # Confirm actual allocator and stdio objects call lock hooks.
                    members = self.tool("ar", "t", archive).splitlines()

                    # Inspect allocator and flockfile separately so either missing lock call is detected.
                    for suffix in ("stdlib_malloc.c.o", "stdio_flockfile.c.o"):

                        # Find the archive member by suffix because build-directory prefixes can vary.
                        member = next(m for m in members if m.endswith(suffix))

                        # Extract this member into the temporary workspace for unresolved-symbol inspection.
                        result = subprocess.run([str(libraries.BINUTILS / "bin/riscv-none-elf-ar"), "x", str(archive), member,], cwd=directory, capture_output=True, text=True)

                        # Require successful extraction before reading external lock-hook references.
                        self.assertEqual(result.returncode, 0, result.stderr)
                        # Read undefined symbols to see whether the compiled member calls retargetable locks.
                        symbols = self.tool("nm", "-u", directory / member)

                        # Recursive-lock calls must be present for multi and absent for single-thread libc.
                        self.assertEqual("__retarget_lock_acquire_recursive" in symbols, self.profile == "multi")

                    # Link the complete TLS/locking caller only for the profile that supports these APIs.
                    if self.profile == "multi":
                        # Choose a linked output for checking TLS symbol type and retained lock fixture references.
                        elf = directory / "tls.elf"

                        # Link caller, errno probe, and lock hooks against the real multi-profile libc.
                        self.tool("gcc", *options, *self.link_options, "-fno-builtin", main, obj, fixture, "-o", elf)

                        # Require a complete link before validating the resulting TLS symbol table.
                        self.assert_no_unresolved_symbols(elf)
                        # Inspect symbol types and included TLS/lock support after final linking.
                        symbols = self.tool("readelf", "-sW", elf)

                        # errno must be a defined global TLS object, not a process-global ordinary variable.
                        self.assertRegex(symbols, r"TLS\s+GLOBAL\s+DEFAULT\s+\d+\s+errno\b")

                        # Require TLS initialization and the test lock-call marker to survive the link.
                        for symbol in ("_init_tls", "_set_tls", "test_lock_calls"):
                            self.assertIn(symbol, symbols)

    def test_profile_selection_and_shared_tools(self):

        # Use the underlying shared compiler as the reference for profile-independent tool queries.
        compiler = libraries.PREFIX / "bin/riscv-none-elf-gcc"

        # Profile selection must not replace compiler version, cc1, assembler, or linker locations.
        for query in (
            "-dumpversion",
            "-print-prog-name=cc1",
            "-print-prog-name=as",
            "-print-prog-name=ld",
        ):

            # Capture the unwrapped compiler response for comparison with this profile's invocation.
            original = subprocess.check_output([str(compiler), query], text=True)

            # Require the profile path to resolve the same shared compiler components.
            self.assertEqual(self.tool("gcc", query), original)

        # Create response-file and header-dependency probes outside the installation.
        with tempfile.TemporaryDirectory() as temporary:

            # Prepare a response file for target options and a C++ source for include-tree inspection.
            response = Path(temporary) / "flags.rsp"
            source = Path(temporary) / "headers.cpp"

            # Include C++ wrappers whose underlying C headers must come from the selected libc profile.
            source.write_text("#include <cstdlib>\n#include <cstdio>\n#include <cerrno>\n")

            # Check runtime paths, header paths, and response-file handling for every profile variant.
            for arch, abi in TARGETS:

                with self.subTest(arch=arch, profile=self.profile):

                    # Keep the requested ISA and ABI identical across direct and response-file invocations.
                    flags = [f"-march={arch}", f"-mabi={abi}"]

                    # Query shared libgcc directly; threading profiles must not create a second libgcc set.
                    original = subprocess.check_output([str(compiler), *flags, "-print-file-name=libgcc.a"], text=True)

                    # Require both invocation paths to resolve the same physical libgcc archive.
                    self.assertEqual(Path(self.tool("gcc", *flags, "-print-file-name=libgcc.a").strip()).resolve(), Path(original.strip()).resolve())

                    # Unlike libgcc, libc, C++ runtimes, and startup code must follow the selected threading profile.
                    for library in ("libc.a", "libstdc++.a", "libsupc++.a", "crt0.o"):

                        # Ask the compiler which concrete runtime file it would link for this profile.
                        selected = self.tool("gcc", *flags, "-print-file-name=" + library).strip()

                        # Require multi-profile paths exactly when the multi profile is under test.
                        self.assertEqual("/picolibc/multi/" in selected, self.profile == "multi")

                    # Inspect real C++ dependency output to detect accidental use of single-profile headers.
                    if self.profile == "multi":
                        dependencies = self.tool("g++", *flags, "-M", source)

                        # Native Windows GCC can mix both path separators in -M.
                        dependencies = dependencies.replace("\\", "/")

                        # Each wrapped C header must come from multi, with no reference to the single-profile include tree.
                        for header in ("stdlib.h", "stdio.h", "errno.h"):

                            self.assertIn("/picolibc/multi/include/" + header, dependencies)
                            self.assertNotIn("/riscv-none-elf/include/" + header, dependencies)

                        # The C++ wrappers themselves must also come from the multi-profile installation.
                        self.assertNotIn("/riscv-none-elf/include/c++/", dependencies)

                    # Move the same target options and library query into a compiler response file.
                    response.write_text(" ".join([*flags, "-print-file-name=libc.a"]))

                    # Response-file invocation must select exactly the same libc as direct command-line options.
                    self.assertEqual(self.tool("gcc", "@" + str(response)), self.tool("gcc", *flags, "-print-file-name=libc.a"))

    def test_formatting_selection(self):

        # Create a formatted-I/O link probe without executing target code.
        with tempfile.TemporaryDirectory() as temporary:

            # Use floating conversions in both printf and scanf so explicit floating-format selection is observable.
            source = Path(temporary) / "format.c"

            # Keep a volatile floating input and disable builtins below to preserve runtime calls.
            source.write_text("#include <stdio.h>\nvolatile double value = 0.5;\n" 'int main(void) { double x; int n = printf("%f", value); ' 'return n + sscanf("0.5", "%lf", &x); }\n')

            # Reuse one temporary ELF path for each independent formatting-mode link.
            elf = source.with_suffix(".elf")

            # Check default integer and explicitly requested floating formatters for every profile variant.
            for arch, abi in TARGETS:

                for floating in (False, True):

                    with self.subTest(arch=arch, floating=floating):

                        # Toggle the picolibc printf/scanf driver options while keeping the source identical.
                        self.tool("gcc", f"-march={arch}", f"-mabi={abi}", "-Oz", "-fno-builtin", *self.link_options, *(["--printf=d", "--scanf=d"] if floating else []), source, "-o", elf)

                        # Require a complete link before identifying which formatting implementations were selected.
                        self.assert_no_unresolved_symbols(elf)
                        # Read the final ELF rather than archive contents so only selected formatter implementations count.
                        symbols = self.tool("nm", "--defined-only", elf)

                        # Both output and input formatting must switch together between integer and double implementations.
                        for routine in ("vfprintf", "vfscanf"):

                            self.assertEqual(f"__d_{routine}" in symbols, floating)
                            self.assertEqual(f"__i_{routine}" in symbols, not floating)


if __name__ == "__main__":

    # Select the installation, threading profile, and launcher-free mode for the integration checks.
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--prefix", required=True, type=Path)
    parser.add_argument("--profile", choices=("single", "multi"), default="single")
    parser.add_argument("--direct-profile", action="store_true", help="caller selects headers/libraries without launchers")

    args = parser.parse_args()
    # Restrict both inherited and picolibc-specific tests to variants required by the chosen profile.
    TARGETS = libraries.TARGETS = profile_targets(args.profile)
    PicolibcTests.profile = args.profile
    PicolibcTests.direct_profile = args.direct_profile

    # Use a multi launcher only for development-style validation; direct mode adds explicit flags in tool().
    libraries.COMPILER_SUFFIX = (
        "-multi" if args.profile == "multi" and not args.direct_profile else ""
    )

    # Point shared runtime checks at the same installed compiler and binutils.
    libraries.PREFIX = args.prefix.resolve()
    libraries.BINUTILS = libraries.PREFIX

    # Run inherited library tests and picolibc-specific checks together.
    unittest.main(argv=[__file__], verbosity=2)
