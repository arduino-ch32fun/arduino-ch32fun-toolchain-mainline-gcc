#!/usr/bin/env python3
"""Shared checks for installed picolibc and C++ libraries; these are not execution tests."""

import argparse
from pathlib import Path
import subprocess
import tempfile
import unittest

from matrix import TARGETS, archive_architectures, extensions

# Force references to allocation, formatted output, and math so a successful C link exercises real archives.
C_SOURCE = r"""
#include <stdio.h>
#include <stdlib.h>
#include <math.h>
volatile double argument = 0.5;
int main(void) {
    char *buffer = (char *)malloc(128);
    if (!buffer) return 1;
    int count = snprintf(buffer, 128, "%d", (int)(sin(argument) * 100));
    puts(buffer);
    free(buffer);
    return count < 0;
}
"""

# Exercise C++ containers and termination without requiring application exceptions.
CPP_SOURCE = r"""
#include <vector>
#include <string>
#include <exception>
volatile int input = 4;
int main() {
    std::vector<std::string> values(input, "toolchain");
    if (input < 0) std::terminate();
    return values.at(0).size();
}
"""


# Profile tests can select development launchers while sharing these runtime checks.
COMPILER_SUFFIX = ""


class LibraryTests(unittest.TestCase):
    """Link small applications against the installed runtimes and inspect their ELF
    attributes and symbols; dummyhost resolves board hooks for link tests only."""

    link_options = ("--oslib=dummyhost",)
    archive_libraries = ("libc.a", "libm.a", "libstdc++.a", "libsupc++.a", "libgcc.a")

    def tool(self, name, *args):

        # Choose installed compiler drivers separately from the binutils used to inspect their output.
        prefix = PREFIX if name in ("gcc", "g++") else BINUTILS

        # Apply a profile launcher suffix only to language drivers; binutils remain shared.
        if name in ("gcc", "g++"):
            name += COMPILER_SUFFIX

        # Capture command output so failed compilation or inspection includes its diagnostics.
        result = subprocess.run([str(prefix / "bin" / ("riscv-none-elf-" + name)), *map(str, args)], capture_output=True, text=True)

        # Fail immediately on a tool error before treating its output as valid evidence.
        self.assertEqual(result.returncode, 0, result.stderr)

        return result.stdout

    def assert_no_unresolved_symbols(self, elf):
        # Optional libc hooks may remain weak.

        undefined = self.tool("nm", "-u", elf)

        # Reject strong undefined symbols while allowing weak optional board hooks.
        self.assertNotRegex(undefined, r"(?m)^\s*U\s+")

    def assert_no_exception_runtime(self, elf):

        # Read demangled symbols from the final link to detect unwanted exception-runtime code.
        symbols = self.tool("nm", "-C", elf)

        # Reject throw, unwind, demangling, and verbose-termination machinery excluded by the small-runtime policy.
        for symbol in (
            "__cxa_throw",
            "__cxa_allocate_exception",
            "__gxx_personality",
            "_Unwind_",
            "__cxa_demangle",
            "__verbose_terminate_handler",
        ):
            self.assertNotIn(symbol, symbols)

    def test_library_selection(self):

        # Track actual resolved archives so two distinct variants cannot accidentally use the same file.
        selected = set()

        # Keep the probe source and emitted object outside the installed toolchain.
        with tempfile.TemporaryDirectory() as temporary:

            # Use a minimal object to obtain canonical ISA attributes without unrelated source requirements.
            source = Path(temporary) / "empty.c"

            source.write_text("int value;\n")
            obj = source.with_suffix(".o")

            # Check library and header selection for every shipped variant.
            for arch, abi in TARGETS:

                options = [f"-march={arch}", f"-mabi={abi}"]

                # Read the installed ABI-specific C++ configuration rather than trusting configure flags alone.
                cpp_macros = self.tool("g++", *options, "-x", "c++", "-dM", "-E", "-include", "bits/c++config.h", source)

                # Require verbose C++ termination to be disabled in the shipped headers.
                self.assertRegex(cpp_macros, r"(?m)^#define _GLIBCXX_VERBOSE 0$")
                # Compile the probe and query its emitted ISA plus the compiler-selected library directory.
                self.tool("gcc", *options, "-c", source, "-o", obj)
                requested = archive_architectures(self.tool("readelf", "-A", obj))[0]
                multilib = self.tool("gcc", *options, "-print-multi-directory").strip()

                # Only the documented rv32imac/ilp32 default may use the root library directory.
                if multilib == ".":
                    self.assertEqual((arch, abi), ("rv32imac", "ilp32"))

                # Inspect every required runtime archive for this architecture/ABI.
                for library in self.archive_libraries:
                    with self.subTest(arch=arch, library=library):

                        # Ask GCC for the actual library path and resolve aliases before comparing uniqueness.
                        path = Path(self.tool("gcc", *options, "-print-file-name=" + library).strip()).resolve()

                        # Require an existing archive distinct from every previously checked target/library combination.
                        self.assertTrue(path.is_file(), str(path))
                        self.assertNotIn(path, selected, "distinct targets reused the same archive")

                        # Remember this archive and verify its location agrees with the selected multilib.
                        selected.add(path)

                        if multilib != ".":
                            self.assertIn("/" + multilib + "/", path.as_posix())

                        # Inspect every archive member's declared ISA, not just members selected by one sample application.
                        attributes = self.tool("readelf", "-A", path)
                        actual = archive_architectures(attributes)

                        # Require nonempty architecture metadata so compatibility checks cannot pass without evidence.
                        self.assertTrue(actual)

                        # No member may require ISA extensions absent from the compiler-generated probe.
                        for member_arch in set(actual):
                            self.assertLessEqual(extensions(member_arch), extensions(requested))

                        # The archive must advertise vendor instructions exactly for vendor-enabled variants.
                        self.assertEqual("xwchc" in attributes, "xwchc" in arch)

    def test_c_and_cpp_links(self):
        # Keep temporary applications and ELF outputs separate from the installation being verified.
        with tempfile.TemporaryDirectory() as temporary:

            directory = Path(temporary)

            # Exercise C allocation/math/stdio and C++ containers/termination with the matching driver.
            for cpp, source in ((False, C_SOURCE), (True, CPP_SOURCE)):

                # Write each language probe with the appropriate source suffix.
                path = directory / ("main.cpp" if cpp else "main.c")

                path.write_text(source)

                # Repeat both normal and LTO links for every required ISA/ABI combination.
                for arch, abi in TARGETS:
                    for lto in (False, True):
                        with self.subTest(cpp=cpp, arch=arch, lto=lto):

                            # Select a temporary output overwritten by each independent link.
                            elf = directory / "test.elf"

                            # Link against real installed runtimes, using dummyhost for board hooks and disabling C++ exceptions.
                            self.tool("g++" if cpp else "gcc", f"-march={arch}", f"-mabi={abi}", "-Oz", "-fno-builtin", *self.link_options, *(["-fno-exceptions"] if cpp else []), *(["-flto"] if lto else []), path, "-lm", "-o", elf)

                            # Require a complete link before checking its architecture and included runtime symbols.
                            self.assert_no_unresolved_symbols(elf)
                            attributes = self.tool("readelf", "-A", elf)

                            # Ensure the final ELF keeps the intended vendor-extension requirement.
                            self.assertEqual("xwchc1p0" in attributes, "xwchc" in arch)
                            # Inspect linked symbols to prove the sample pulled in the expected runtime functionality.
                            symbols = self.tool("nm", elf)

                            # Require allocator and language-specific library routines used by the probes.
                            for symbol in (
                                ("malloc", "abort")
                                if cpp
                                else ("malloc", "snprintf", "sin")
                            ):
                                self.assertIn(symbol, symbols)

                            # The C++ link must not pull in the exception machinery intentionally omitted by this toolchain.
                            if cpp:
                                self.assert_no_exception_runtime(elf)

    def test_default_target(self):

        # Test a caller that omits ISA/ABI options and relies on the compiler's configured default.
        with tempfile.TemporaryDirectory() as temporary:

            # Use the same C++ container probe so the default path must resolve its runtime libraries too.
            source = Path(temporary) / "main.cpp"

            # Write the probe and choose its linked ELF destination.
            source.write_text(CPP_SOURCE)
            elf = source.with_suffix(".elf")

            # Compile and link using only the default target selection and bare-metal dummyhost hooks.
            self.tool("g++", "-Oz", "-fno-exceptions", *self.link_options, source, "-o", elf)

            # The default must link completely, remain free of exception machinery, and avoid Xwchc requirements.
            self.assert_no_unresolved_symbols(elf)
            self.assert_no_exception_runtime(elf)
            self.assertNotIn("xwchc", self.tool("readelf", "-A", elf))

    def test_unsupported_targets_do_not_link_using_default_libraries(self):

        # Construct a minimal link probe for baseline variants that have no shipped matching multilib.
        with tempfile.TemporaryDirectory() as temporary:

            # Keep source requirements trivial so failure comes from library selection.
            source = Path(temporary) / "main.c"

            source.write_text("int main(void) { return 0; }\n")

            # Exercise each unsupported baseline ABI/ISA that might otherwise fall back to the default libraries.
            for arch, abi in (
                ("rv32ec", "ilp32e"),
                ("rv32imc", "ilp32"),
                ("rv32imafc", "ilp32f"),
            ):
                with self.subTest(arch=arch):

                    # Invoke the actual selected profile driver and capture the expected link rejection.
                    result = subprocess.run([str(PREFIX / ("bin/riscv-none-elf-gcc" + COMPILER_SUFFIX)), f"-march={arch}", f"-mabi={abi}", *self.link_options, str(source), "-o", str(source.with_suffix(".elf")),], capture_output=True, text=True)

                    # Require both failure and the specific missing-multilib diagnostic, not an arbitrary link error.
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Cannot find suitable multilib set", result.stderr)


if __name__ == "__main__":

    # Choose installed tool roots before running the shared library integration suite.
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--prefix", required=True, type=Path)
    parser.add_argument("--binutils-prefix", type=Path)

    args = parser.parse_args()
    PREFIX = args.prefix.resolve()
    BINUTILS = args.binutils_prefix.resolve() if args.binutils_prefix else PREFIX

    # Run checks with only unittest arguments after resolving the tool locations.
    unittest.main(argv=[__file__], verbosity=2)
