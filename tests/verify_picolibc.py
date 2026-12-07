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

    direct_profile = False

    def tool(self, name, *args):

        if not (
            self.direct_profile and self.profile == "multi" and name in ("gcc", "g++")
        ):
            return super().tool(name, *args)

        # The caller supplies profile flags directly; no installed launcher.
        expanded = []

        for arg in map(str, args):
            expanded.extend(
                shlex.split(Path(arg[1:]).read_text()) if arg.startswith("@") else [arg]
            )

        flags = [arg for arg in expanded if arg.startswith(("-march=", "-mabi="))]

        compiler = libraries.PREFIX / "bin/riscv-none-elf-gcc"

        multilib = subprocess.check_output(
            [str(compiler), *flags, "-print-multi-directory"], text=True
        ).strip()

        profile = libraries.PREFIX / "riscv-none-elf/picolibc/multi"

        extra = ["-B" + str(profile / "lib") + "/"]

        if name == "g++" and "-nostdinc++" not in expanded:
            version = subprocess.check_output(
                [str(compiler), "-dumpversion"], text=True
            ).strip()

            headers = profile / "include/c++" / version

            extra.append("-nostdinc++")

            for directory in (
                headers,
                headers / "riscv-none-elf" / multilib,
                headers / "backward",
            ):
                extra.extend(("-isystem", str(directory)))

        extra.extend(("-isystem", str(profile / "include")))

        return super().tool(name, *extra, *args)

    def test_libc_configuration_and_objects(self):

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

        threading = (
            "__THREAD_LOCAL_STORAGE",
            "__THREAD_LOCAL_STORAGE_API",
            "__STDIO_LOCKING",
        )

        enabled = ("__TINY_STDIO", "__PREFER_SIZE_OVER_SPEED")

        if self.profile == "multi":
            enabled += threading

            disabled += ("__SINGLE_THREAD",)
        else:
            enabled += ("__SINGLE_THREAD",)

            disabled += threading

        with tempfile.TemporaryDirectory() as temporary:

            directory = Path(temporary)

            source = directory / "profile.c"

            source.write_text(
                "#include <picolibc.h>\n#include <limits.h>\n#include <sys/syslimits.h>\n"
            )

            for arch, abi in TARGETS:

                with self.subTest(arch=arch):

                    options = [f"-march={arch}", f"-mabi={abi}"]

                    macros = self.tool("gcc", *options, "-dM", "-E", source)

                    self.assertRegex(
                        macros, r'(?m)^#define __PICOLIBC_VERSION__ "1\.8\.12"$'
                    )

                    for macro in enabled:
                        self.assertRegex(macros, rf"(?m)^#define {macro}(?: |$)")

                    self.assertRegex(macros, r"(?m)^#define __IO_DEFAULT 'i'$")
                    self.assertRegex(macros, r"(?m)^#define ATEXIT_MAX 32$")

                    for macro in disabled:
                        self.assertNotRegex(macros, rf"(?m)^#define {macro}(?: |$)")

                    library = Path(
                        self.tool("gcc", *options, "-print-file-name=libc.a").strip()
                    )

                    symbols = self.tool("nm", "--defined-only", library)

                    self.assertIn(" B __malloc_free_list", symbols)
                    self.assertNotIn(" _impure_ptr", symbols)

                    sections = self.tool("readelf", "-SW", library)

                    self.assertTrue(".text.malloc" in sections)

                    if self.profile == "multi":
                        self.assertRegex(sections, r"\.(?:tdata|tbss)(?:\.|\s)")

                        for symbol in (
                            "_init_tls",
                            "_set_tls",
                            "__retarget_lock_acquire_recursive",
                        ):
                            self.assertIn(symbol, symbols)
                    else:
                        self.assertNotRegex(sections, r"\.(?:tdata|tbss)(?:\.|\s)")

                    # The fixed exit table must not depend on heap allocation.
                    members = self.tool("ar", "t", library).splitlines()

                    member = next(name for name in members if "exitprocs.c.o" in name)

                    result = subprocess.run(
                        [
                            str(libraries.BINUTILS / "bin/riscv-none-elf-ar"),
                            "x",
                            str(library),
                            member,
                        ],
                        cwd=directory,
                        capture_output=True,
                        text=True,
                    )

                    self.assertEqual(result.returncode, 0, result.stderr)

                    undefined = self.tool("nm", "-u", directory / member)

                    self.assertNotRegex(
                        undefined, r"\b(?:malloc|calloc|realloc|free)\b"
                    )

    def test_threading_contract(self):

        with tempfile.TemporaryDirectory() as temporary:

            directory = Path(temporary)

            source = directory / "tls.c"

            source.write_text(
                "#include <errno.h>\nint *error_address(void) { return &errno; }\n"
            )

            main = directory / "main.c"

            main.write_text(
                "#include <picotls.h>\n#include <stdlib.h>\n#include <stdio.h>\n"
                "extern int *error_address(void);\n"
                "int main(void) { void *tls = malloc(_tls_size()); "
                "_init_tls(tls); _set_tls(tls); *error_address() = 7; "
                'flockfile(stdout); printf("%d", *error_address()); '
                "funlockfile(stdout); return 0; }\n"
            )

            fixture = Path(__file__).parent / "fixtures/picolibc-locks.c"

            for arch, abi in TARGETS:

                with self.subTest(arch=arch, profile=self.profile):

                    options = [f"-march={arch}", f"-mabi={abi}", "-Oz"]

                    obj = directory / "tls.o"

                    self.tool("gcc", *options, "-c", source, "-o", obj)

                    relocations = self.tool("readelf", "-rW", obj)

                    self.assertEqual(
                        "R_RISCV_TPREL" in relocations, self.profile == "multi"
                    )

                    archive = Path(
                        self.tool("gcc", *options, "-print-file-name=libc.a").strip()
                    )

                    # Confirm actual allocator and stdio objects call lock hooks.
                    members = self.tool("ar", "t", archive).splitlines()

                    for suffix in ("stdlib_malloc.c.o", "stdio_flockfile.c.o"):

                        member = next(m for m in members if m.endswith(suffix))

                        result = subprocess.run(
                            [
                                str(libraries.BINUTILS / "bin/riscv-none-elf-ar"),
                                "x",
                                str(archive),
                                member,
                            ],
                            cwd=directory,
                            capture_output=True,
                            text=True,
                        )

                        self.assertEqual(result.returncode, 0, result.stderr)

                        symbols = self.tool("nm", "-u", directory / member)

                        self.assertEqual(
                            "__retarget_lock_acquire_recursive" in symbols,
                            self.profile == "multi",
                        )

                    if self.profile == "multi":
                        elf = directory / "tls.elf"

                        self.tool(
                            "gcc",
                            *options,
                            *self.link_options,
                            "-fno-builtin",
                            main,
                            obj,
                            fixture,
                            "-o",
                            elf,
                        )

                        self.assert_no_unresolved_symbols(elf)

                        symbols = self.tool("readelf", "-sW", elf)

                        self.assertRegex(
                            symbols, r"TLS\s+GLOBAL\s+DEFAULT\s+\d+\s+errno\b"
                        )

                        for symbol in ("_init_tls", "_set_tls", "test_lock_calls"):
                            self.assertIn(symbol, symbols)

    def test_profile_selection_and_shared_tools(self):

        compiler = libraries.PREFIX / "bin/riscv-none-elf-gcc"

        for query in (
            "-dumpversion",
            "-print-prog-name=cc1",
            "-print-prog-name=as",
            "-print-prog-name=ld",
        ):

            original = subprocess.check_output([str(compiler), query], text=True)

            self.assertEqual(self.tool("gcc", query), original)

        with tempfile.TemporaryDirectory() as temporary:

            response = Path(temporary) / "flags.rsp"

            source = Path(temporary) / "headers.cpp"

            source.write_text(
                "#include <cstdlib>\n#include <cstdio>\n#include <cerrno>\n"
            )

            for arch, abi in TARGETS:

                with self.subTest(arch=arch, profile=self.profile):

                    flags = [f"-march={arch}", f"-mabi={abi}"]

                    original = subprocess.check_output(
                        [str(compiler), *flags, "-print-file-name=libgcc.a"], text=True
                    )

                    self.assertEqual(
                        Path(
                            self.tool(
                                "gcc", *flags, "-print-file-name=libgcc.a"
                            ).strip()
                        ).resolve(),
                        Path(original.strip()).resolve(),
                    )

                    for library in ("libc.a", "libstdc++.a", "libsupc++.a", "crt0.o"):

                        selected = self.tool(
                            "gcc", *flags, "-print-file-name=" + library
                        ).strip()

                        self.assertEqual(
                            "/picolibc/multi/" in selected, self.profile == "multi"
                        )

                    if self.profile == "multi":
                        dependencies = self.tool("g++", *flags, "-M", source)

                        # Native Windows GCC can mix both path separators in -M.
                        dependencies = dependencies.replace("\\", "/")

                        for header in ("stdlib.h", "stdio.h", "errno.h"):

                            self.assertIn(
                                "/picolibc/multi/include/" + header, dependencies
                            )
                            self.assertNotIn(
                                "/riscv-none-elf/include/" + header, dependencies
                            )

                        self.assertNotIn("/riscv-none-elf/include/c++/", dependencies)

                    response.write_text(" ".join([*flags, "-print-file-name=libc.a"]))

                    self.assertEqual(
                        self.tool("gcc", "@" + str(response)),
                        self.tool("gcc", *flags, "-print-file-name=libc.a"),
                    )

    def test_formatting_selection(self):

        with tempfile.TemporaryDirectory() as temporary:

            source = Path(temporary) / "format.c"

            source.write_text(
                "#include <stdio.h>\nvolatile double value = 0.5;\n"
                'int main(void) { double x; int n = printf("%f", value); '
                'return n + sscanf("0.5", "%lf", &x); }\n'
            )

            elf = source.with_suffix(".elf")

            for arch, abi in TARGETS:

                for floating in (False, True):

                    with self.subTest(arch=arch, floating=floating):

                        self.tool(
                            "gcc",
                            f"-march={arch}",
                            f"-mabi={abi}",
                            "-Oz",
                            "-fno-builtin",
                            *self.link_options,
                            *(["--printf=d", "--scanf=d"] if floating else []),
                            source,
                            "-o",
                            elf,
                        )

                        self.assert_no_unresolved_symbols(elf)

                        symbols = self.tool("nm", "--defined-only", elf)

                        for routine in ("vfprintf", "vfscanf"):

                            self.assertEqual(f"__d_{routine}" in symbols, floating)
                            self.assertEqual(f"__i_{routine}" in symbols, not floating)


if __name__ == "__main__":
    
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--prefix", required=True, type=Path)
    parser.add_argument("--profile", choices=("single", "multi"), default="single")
    parser.add_argument(
        "--direct-profile",
        action="store_true",
        help="caller selects headers/libraries without launchers",
    )

    args = parser.parse_args()

    TARGETS = libraries.TARGETS = profile_targets(args.profile)

    PicolibcTests.profile = args.profile

    PicolibcTests.direct_profile = args.direct_profile

    libraries.COMPILER_SUFFIX = (
        "-multi" if args.profile == "multi" and not args.direct_profile else ""
    )

    libraries.PREFIX = args.prefix.resolve()

    libraries.BINUTILS = libraries.PREFIX

    unittest.main(argv=[__file__], verbosity=2)
