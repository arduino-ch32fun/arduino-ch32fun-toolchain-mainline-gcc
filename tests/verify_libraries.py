#!/usr/bin/env python3
"""Shared checks for installed picolibc and C++ libraries; these are not execution tests."""

import argparse
from pathlib import Path
import subprocess
import tempfile
import unittest

from matrix import TARGETS, archive_architectures, extensions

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


COMPILER_SUFFIX = ""


class LibraryTests(unittest.TestCase):
    """Link small applications against the installed runtimes and inspect their ELF
    attributes and symbols; dummyhost resolves board hooks for link tests only."""

    link_options = ("--oslib=dummyhost",)

    archive_libraries = ("libc.a", "libm.a", "libstdc++.a", "libsupc++.a", "libgcc.a")

    def tool(self, name, *args):

        prefix = PREFIX if name in ("gcc", "g++") else BINUTILS

        if name in ("gcc", "g++"):
            name += COMPILER_SUFFIX

        result = subprocess.run(
            [str(prefix / "bin" / ("riscv-none-elf-" + name)), *map(str, args)],
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 0, result.stderr)

        return result.stdout

    def assert_no_unresolved_symbols(self, elf):
        # Optional libc hooks may remain weak.

        undefined = self.tool("nm", "-u", elf)

        self.assertNotRegex(undefined, r"(?m)^\s*U\s+")

    def assert_no_exception_runtime(self, elf):

        symbols = self.tool("nm", "-C", elf)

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

        selected = set()

        with tempfile.TemporaryDirectory() as temporary:

            source = Path(temporary) / "empty.c"

            source.write_text("int value;\n")

            obj = source.with_suffix(".o")

            for arch, abi in TARGETS:

                options = [f"-march={arch}", f"-mabi={abi}"]

                cpp_macros = self.tool(
                    "g++",
                    *options,
                    "-x",
                    "c++",
                    "-dM",
                    "-E",
                    "-include",
                    "bits/c++config.h",
                    source,
                )

                self.assertRegex(cpp_macros, r"(?m)^#define _GLIBCXX_VERBOSE 0$")

                self.tool("gcc", *options, "-c", source, "-o", obj)

                requested = archive_architectures(self.tool("readelf", "-A", obj))[0]

                multilib = self.tool("gcc", *options, "-print-multi-directory").strip()

                if multilib == ".":
                    self.assertEqual((arch, abi), ("rv32imac", "ilp32"))

                for library in self.archive_libraries:
                    with self.subTest(arch=arch, library=library):

                        path = Path(
                            self.tool(
                                "gcc", *options, "-print-file-name=" + library
                            ).strip()
                        ).resolve()

                        self.assertTrue(path.is_file(), str(path))
                        self.assertNotIn(
                            path, selected, "distinct targets reused the same archive"
                        )

                        selected.add(path)

                        if multilib != ".":
                            self.assertIn("/" + multilib + "/", path.as_posix())

                        attributes = self.tool("readelf", "-A", path)

                        actual = archive_architectures(attributes)

                        self.assertTrue(actual)

                        for member_arch in set(actual):
                            self.assertLessEqual(
                                extensions(member_arch), extensions(requested)
                            )

                        self.assertEqual("xwchc" in attributes, "xwchc" in arch)

    def test_c_and_cpp_links(self):
        with tempfile.TemporaryDirectory() as temporary:

            directory = Path(temporary)

            for cpp, source in ((False, C_SOURCE), (True, CPP_SOURCE)):

                path = directory / ("main.cpp" if cpp else "main.c")

                path.write_text(source)

                for arch, abi in TARGETS:
                    for lto in (False, True):
                        with self.subTest(cpp=cpp, arch=arch, lto=lto):

                            elf = directory / "test.elf"

                            self.tool(
                                "g++" if cpp else "gcc",
                                f"-march={arch}",
                                f"-mabi={abi}",
                                "-Oz",
                                "-fno-builtin",
                                *self.link_options,
                                *(["-fno-exceptions"] if cpp else []),
                                *(["-flto"] if lto else []),
                                path,
                                "-lm",
                                "-o",
                                elf,
                            )

                            self.assert_no_unresolved_symbols(elf)

                            attributes = self.tool("readelf", "-A", elf)

                            self.assertEqual("xwchc1p0" in attributes, "xwchc" in arch)

                            symbols = self.tool("nm", elf)

                            for symbol in (
                                ("malloc", "abort")
                                if cpp
                                else ("malloc", "snprintf", "sin")
                            ):
                                self.assertIn(symbol, symbols)

                            if cpp:
                                self.assert_no_exception_runtime(elf)

    def test_default_target(self):

        with tempfile.TemporaryDirectory() as temporary:

            source = Path(temporary) / "main.cpp"

            source.write_text(CPP_SOURCE)

            elf = source.with_suffix(".elf")

            self.tool(
                "g++", "-Oz", "-fno-exceptions", *self.link_options, source, "-o", elf
            )

            self.assert_no_unresolved_symbols(elf)
            self.assert_no_exception_runtime(elf)
            self.assertNotIn("xwchc", self.tool("readelf", "-A", elf))

    def test_unsupported_targets_do_not_link_using_default_libraries(self):

        with tempfile.TemporaryDirectory() as temporary:

            source = Path(temporary) / "main.c"

            source.write_text("int main(void) { return 0; }\n")

            for arch, abi in (
                ("rv32ec", "ilp32e"),
                ("rv32imc", "ilp32"),
                ("rv32imafc", "ilp32f"),
            ):
                with self.subTest(arch=arch):

                    result = subprocess.run(
                        [
                            str(PREFIX / ("bin/riscv-none-elf-gcc" + COMPILER_SUFFIX)),
                            f"-march={arch}",
                            f"-mabi={abi}",
                            *self.link_options,
                            str(source),
                            "-o",
                            str(source.with_suffix(".elf")),
                        ],
                        capture_output=True,
                        text=True,
                    )

                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Cannot find suitable multilib set", result.stderr)


if __name__ == "__main__":
    
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--prefix", required=True, type=Path)
    parser.add_argument("--binutils-prefix", type=Path)

    args = parser.parse_args()

    PREFIX = args.prefix.resolve()

    BINUTILS = args.binutils_prefix.resolve() if args.binutils_prefix else PREFIX

    unittest.main(argv=[__file__], verbosity=2)
