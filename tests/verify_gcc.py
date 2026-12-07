#!/usr/bin/env python3
"""Test GCC Xwchc and WCH fast interrupts using installed C/C++ tools."""

import argparse
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from matrix import TARGETS as LIBRARY_TARGETS, archive_architectures, extensions

# Compile-only coverage includes architectures without a shipped multilib.
BASELINE_ARCHITECTURES = (
    ("rv32ec", "ilp32e"),
    ("rv32imc", "ilp32"),
    ("rv32imac", "ilp32"),
    ("rv32imafc", "ilp32f"),
)

LOAD_STORE = """
unsigned load_byte(const volatile unsigned char *p) { return p[3]; }
unsigned load_half(const volatile unsigned short *p) { return p[7]; }
void store_byte(volatile unsigned char *p, unsigned char v) { p[3] = v; }
void store_half(volatile unsigned short *p, unsigned short v) { p[7] = v; }
"""


class GccXwchcTests(unittest.TestCase):
    """Check extension recognition, emitted objects, and installed multilib links.

    Baseline targets must stay usable without opting into Xwchc."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()

        self.addCleanup(self.temp.cleanup)

        self.directory = Path(self.temp.name)

    def run_tool(self, tool, *args, input=None, success=True):
        prefix = PREFIX if tool in ("gcc", "g++") else BINUTILS

        result = subprocess.run(
            [str(prefix / "bin" / f"riscv-none-elf-{tool}"), *map(str, args)],
            input=input,
            capture_output=True,
            text=True,
            env={**os.environ, "LC_ALL": "C"},
        )

        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, "invalid input accepted")

        return result.stdout + (result.stderr if not success else "")

    def compile(self, source, arch, abi, name="test", extra=(), cpp=False):
        obj = self.directory / f"{name}.o"

        self.run_tool(
            "g++" if cpp else "gcc",
            f"-march={arch}",
            f"-mabi={abi}",
            "-Oz",
            "-ffreestanding",
            "-fno-builtin",
            "-x",
            "c++" if cpp else "c",
            *extra,
            "-c",
            "-",
            "-o",
            obj,
            input=source,
        )

        return obj

    def text_bytes(self, obj):
        binary = obj.with_suffix(".bin")

        self.run_tool("objcopy", "-O", "binary", "-j", ".text", obj, binary)

        return binary.read_bytes()

    def test_wch_fast_integer_preservation(self):
        """Hardware-saved GPRs need no spill; every modified s register still does."""

        targets = set(BASELINE_ARCHITECTURES) | set(LIBRARY_TARGETS)
        targets |= {(arch + "_xwchc", abi) for arch, abi in BASELINE_ARCHITECTURES}

        for arch, abi in sorted(targets):
            if "zve" in arch:
                continue  # Exercised as an explicit rejection below.

            with self.subTest(arch=arch, abi=abi):
                saved = ["s0", "s1"]
                hardware = ["ra", "t0", "t1", "t2", *[f"a{i}" for i in range(6)]]
                if abi != "ilp32e":
                    saved += [f"s{i}" for i in range(2, 12)]
                    hardware += ["a6", "a7", "t3", "t4", "t5", "t6"]
                clobbers = ", ".join(f'"{register}"' for register in saved + hardware)
                source = ('__attribute__((interrupt("WCH-Interrupt-fast"))) '
                          'void irq(void) { __asm__ volatile ("" ::: ' + clobbers + '); }')
                obj = self.compile(source, arch, abi,
                                   extra=("-Werror=attributes", "-save-temps=obj"))
                assembly = obj.with_suffix(".s").read_text()
                self.assertIn("mret", assembly)
                for register in saved:
                    self.assertRegex(assembly, rf"\bsw\s+{register},")
                    self.assertRegex(assembly, rf"\blw\s+{register},")
                for register in hardware:
                    # GCC reserves t0 for FCSR/large-frame handling, even though
                    # HPE also preserves it. Keeping this spill is intentional.
                    if register != "t0":
                        self.assertNotRegex(assembly, rf"\b[sl]w\s+{register},")
                self.assertNotRegex(assembly, r"\bret\b")

    def test_wch_fast_calls_and_large_frames(self):
        """Calls must return through mret, with stack locals and frame pointers intact."""

        source = '''extern void use(volatile char *);
__attribute__((interrupt("WCH-Interrupt-fast"))) void irq(void) {
    volatile char buffer[8192];
    buffer[0] = 1;
    buffer[8191] = 2;
    use(buffer);
}'''
        for arch, abi in BASELINE_ARCHITECTURES:
            for optimization in ("-O0", "-O2", "-Oz"):
                with self.subTest(arch=arch, optimization=optimization):
                    obj = self.compile(source, arch, abi, extra=(
                        optimization, "-fno-omit-frame-pointer", "-save-temps=obj",
                        "-Werror=attributes", "-msave-restore", "-frename-registers",
                    ))
                    assembly = obj.with_suffix(".s").read_text()
                    self.assertRegex(assembly, r"\bcall\s+use")
                    self.assertIn("mret", assembly)
                    self.assertRegex(assembly, r"\bsw\s+s0,")
                    self.assertRegex(assembly, r"\blw\s+s0,")
                    self.assertNotRegex(assembly, r"\b[sl]w\s+ra,")
                    self.assertNotRegex(assembly, r"\btail\s+use|__riscv_save|__riscv_restore")

    def test_wch_fast_float_context(self):
        """Both FP data and rounding/exception state survive leaf and calling ISRs."""

        sources = (
            '__attribute__((interrupt("WCH-Interrupt-fast"))) void irq(void) '
            '{ __asm__ volatile ("" ::: "fa0", "fs0"); }',
            'extern void use(void); __attribute__((interrupt("WCH-Interrupt-fast"))) '
            'void irq(void) { use(); }',
        )
        for source in sources:
            for suffix in ("", "_xwchc"):
                with self.subTest(source=source, suffix=suffix):
                    obj = self.compile(source, "rv32imafc" + suffix, "ilp32f",
                                       extra=("-save-temps=obj", "-Werror=attributes"))
                    assembly = obj.with_suffix(".s").read_text()
                    registers = ["fa0", "fs0"] if "asm" in source else [
                        *[f"ft{i}" for i in range(12)], *[f"fa{i}" for i in range(8)],
                    ]
                    for register in registers:
                        self.assertRegex(assembly, rf"\bfsw\s+{register},")
                        self.assertRegex(assembly, rf"\bflw\s+{register},")
                    self.assertRegex(assembly, r"\bfrcsr\s+t0")
                    self.assertRegex(assembly, r"\bfscsr\s+t0")
                    self.assertIn("mret", assembly)

    def test_wch_fast_diagnostics(self):
        """Unsupported contexts and invalid ISR declarations must fail compilation."""

        cases = (
            ('__attribute__((interrupt("WCH-Interrupt-fast"))) int irq(void) { return 0; }',
             "rv32imac", "ilp32", "cannot return a value"),
            ('__attribute__((interrupt("WCH-Interrupt-fast"))) void irq(int a) {}',
             "rv32imac", "ilp32", "cannot have arguments"),
            ('__attribute__((naked, interrupt("WCH-Interrupt-fast"))) void irq(void) {}',
             "rv32imac", "ilp32", "mutually exclusive"),
            ('void irq(void) __attribute__((interrupt("machine"))); '
             'void irq(void) __attribute__((interrupt("WCH-Interrupt-fast")));',
             "rv32imac", "ilp32", "different interrupt type"),
            ('__attribute__((interrupt("WCH-Interrupt-fast"))) void irq(void) {}',
             "rv64imac", "lp64", "requires RV32"),
            ('__attribute__((target("arch=+zve64x"), interrupt("WCH-Interrupt-fast"))) '
             'void irq(void) {}', "rv32imac", "ilp32", "requires RV32"),
        )
        for source, arch, abi, diagnostic in cases:
            with self.subTest(arch=arch, diagnostic=diagnostic):
                output = self.run_tool("gcc", f"-march={arch}", f"-mabi={abi}",
                                       "-Werror=attributes", "-x", "c", "-S", "-",
                                       "-o", os.devnull, input=source, success=False)
                self.assertIn(diagnostic, output)
                self.assertNotIn("internal compiler error", output)

        unsupported = {"rv32imac_zve64x", "rv32imac_zfinx", "rv32imac_xtheadint",
                       "rv32imac_zicfiss"}
        unsupported.update(arch for arch, _ in LIBRARY_TARGETS if "zve" in arch)
        for arch in sorted(unsupported):
            with self.subTest(arch=arch):
                output = self.run_tool(
                    "gcc", f"-march={arch}", "-mabi=ilp32", "-x", "c", "-S", "-",
                    "-o", os.devnull,
                    input='__attribute__((interrupt("WCH-Interrupt-fast"))) void irq(void) {}',
                    success=False,
                )
                self.assertIn("WCH-Interrupt-fast requires RV32", output)
                self.assertNotIn("internal compiler error", output)

    def test_wch_fast_cxx_lto_and_standard_interrupt(self):
        """LTO keeps the ISR convention; standard machine handlers still save GPRs."""

        for arch, abi in BASELINE_ARCHITECTURES:
            with self.subTest(arch=arch):
                source = '''extern "C" void use(void);
extern "C" __attribute__((interrupt("WCH-Interrupt-fast"), used))
void irq(void) { use(); }
extern "C" __attribute__((interrupt("machine"), used))
void standard(void) { use(); }'''
                implementation = self.compile(source, arch, abi, "irq",
                                              ("-flto", "-Werror=attributes"), cpp=True)
                callee = self.compile('volatile unsigned counter; '
                                      '__attribute__((noinline)) void use(void) { counter++; }',
                                      arch, abi, "callee", ("-flto",))
                linked = self.directory / "interrupt.elf"
                self.run_tool("gcc", f"-march={arch}", f"-mabi={abi}", "-Oz", "-flto",
                              "-nostdlib", "-Wl,-e,irq", implementation, callee, "-o", linked)
                dump = self.run_tool("objdump", "-d", linked)
                fast = dump.split("<irq>:")[1].split("\n\n")[0]
                standard = dump.split("<standard>:")[1].split("\n\n")[0]
                self.assertIn("mret", fast)
                self.assertIn("mret", standard)
                self.assertNotRegex(fast, r"\bsw\s+ra,")
                self.assertRegex(standard, r"\bsw\s+ra,")

    def test_macros_and_arch_attributes(self):

        for arch, abi in BASELINE_ARCHITECTURES:

            for extension in ("", "_xwchc", "_xwchc1p0"):

                with self.subTest(arch=arch + extension, abi=abi):

                    macros = self.run_tool(
                        "gcc",
                        f"-march={arch}{extension}",
                        f"-mabi={abi}",
                        "-dM",
                        "-E",
                        "-x",
                        "c",
                        "-",
                        input="",
                    )

                    if extension:
                        self.assertIn("#define __riscv_xwchc 1000000", macros)
                        self.assertIn("#define __riscv_zca 1000000", macros)
                    else:
                        self.assertNotIn("__riscv_xwchc", macros)

                    obj = self.compile(LOAD_STORE, arch + extension, abi)

                    attributes = self.run_tool("readelf", "-A", obj)

                    self.assertEqual("xwchc1p0" in attributes, bool(extension))

    def test_assembler_compression_and_baseline_isolation(self):

        for arch, abi in BASELINE_ARCHITECTURES:

            with self.subTest(arch=arch):

                baseline = self.compile(LOAD_STORE, arch, abi, name="baseline")

                vendor = self.compile(LOAD_STORE, arch + "_xwchc", abi, name="vendor")

                plain = self.run_tool("objdump", "-d", "-Mno-aliases", baseline)

                compressed = self.run_tool("objdump", "-d", "-Mno-aliases", vendor)

                self.assertNotIn("qk.c.", plain)

                for instruction in ("lbu", "lhu", "sb", "sh"):
                    self.assertIn("qk.c." + instruction, compressed)

                self.assertLess(
                    len(self.text_bytes(vendor)), len(self.text_bytes(baseline))
                )

    def test_invalid_architectures(self):

        for arch, abi, message in (
            ("rv64ic_xwchc", "lp64", "xwchc requires rv32"),
            ("rv32imafdc_xwchc", "ilp32d", "xwchc conflicts with d"),
            ("rv32ic_zcb_xwchc", "ilp32", "xwchc conflicts with zcb"),
            ("rv32ic_xw", "ilp32", "xw"),
        ):

            with self.subTest(arch=arch):

                output = self.run_tool(
                    "gcc",
                    f"-march={arch}",
                    f"-mabi={abi}",
                    "-S",
                    "-x",
                    "c",
                    "-",
                    "-o",
                    os.devnull,
                    input="int value;",
                    success=False,
                )

                self.assertIn(message, output)

    def test_multilib_and_libgcc_link(self):

        source = "unsigned long long _start(unsigned long long a, unsigned long long b) { return a / b; }"

        multilibs = self.run_tool("gcc", "-print-multi-lib").strip().splitlines()

        self.assertEqual(len(multilibs), len(LIBRARY_TARGETS))

        selected = set()

        for arch, abi in LIBRARY_TARGETS:

            with self.subTest(arch=arch):

                options = [f"-march={arch}", f"-mabi={abi}"]

                directory = self.run_tool(
                    "gcc", *options, "-print-multi-directory"
                ).strip()

                augmented = self.run_tool(
                    "gcc",
                    f"-march={arch}_zicsr_zifencei",
                    f"-mabi={abi}",
                    "-print-multi-directory",
                ).strip()

                self.assertEqual(directory, augmented)

                library = Path(
                    self.run_tool("gcc", *options, "-print-libgcc-file-name").strip()
                ).resolve()

                self.assertTrue(library.is_file(), str(library))
                self.assertNotIn(
                    library, selected, "distinct targets reused the same libgcc"
                )

                selected.add(library)

                if directory != ".":
                    self.assertIn("/" + directory + "/", library.as_posix())
                else:
                    self.assertEqual((arch, abi), ("rv32imac", "ilp32"))

                obj = self.compile(source, arch, abi)

                requested = archive_architectures(self.run_tool("readelf", "-A", obj))[
                    0
                ]

                attributes = self.run_tool("readelf", "-A", library)

                actual = archive_architectures(attributes)

                self.assertTrue(actual)

                for member_arch in set(actual):
                    self.assertLessEqual(extensions(member_arch), extensions(requested))

                self.assertEqual("xwchc" in attributes, "xwchc" in arch)

                linked = self.directory / "linked.elf"

                self.run_tool(
                    "gcc",
                    *options,
                    "-nostdlib",
                    "-Wl,-e,_start",
                    obj,
                    "-lgcc",
                    "-o",
                    linked,
                )

                self.assertIn("__udivdi3", self.run_tool("nm", linked))

    def test_cxx_and_lto(self):
        source = """template<class T> T read_value(const volatile T *p) { return p[3]; }
extern "C" unsigned load(const volatile unsigned char *p) { return read_value(p); }
"""

        caller = "extern unsigned load(const volatile unsigned char *); unsigned _start(const volatile unsigned char *p) { return load(p); }"

        for arch, abi in BASELINE_ARCHITECTURES:

            for lto in (False, True):

                with self.subTest(arch=arch, lto=lto):

                    flags = ("-flto",) if lto else ()

                    implementation = self.compile(
                        source, arch + "_xwchc", abi, "cxx", flags, cpp=True
                    )

                    entry = self.compile(caller, arch + "_xwchc", abi, "entry", flags)

                    linked = self.directory / "cxx.elf"

                    self.run_tool(
                        "g++",
                        f"-march={arch}_xwchc",
                        f"-mabi={abi}",
                        "-Oz",
                        *flags,
                        "-nostdlib",
                        "-Wl,-e,_start",
                        entry,
                        implementation,
                        "-lgcc",
                        "-o",
                        linked,
                    )

                    self.assertIn(
                        "qk.c.lbu",
                        self.run_tool("objdump", "-d", "-Mno-aliases", linked),
                    )

    def test_implied_zca_and_function_target(self):
        
        obj = self.compile(LOAD_STORE, "rv32i_xwchc", "ilp32")

        attributes = self.run_tool("readelf", "-A", obj)

        self.assertIn("zca1p0", attributes)
        self.assertIn("xwchc1p0", attributes)

        source = """__attribute__((target("arch=+xwchc")))
unsigned enabled(const volatile unsigned char *p) { return p[3]; }
unsigned baseline(const volatile unsigned char *p) { return p[3]; }
"""

        obj = self.compile(source, "rv32ic", "ilp32")

        dump = self.run_tool("objdump", "-d", "-Mno-aliases", obj)

        enabled = dump.split("<enabled>:")[1].split("\n\n")[0]

        baseline = dump.split("<baseline>:")[1].split("\n\n")[0]

        self.assertIn("qk.c.lbu", enabled)
        self.assertNotIn("qk.c.", baseline)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--prefix", required=True, type=Path)
    parser.add_argument("--binutils-prefix", type=Path)

    args = parser.parse_args()

    PREFIX = args.prefix.resolve()

    BINUTILS = args.binutils_prefix.resolve() if args.binutils_prefix else PREFIX

    unittest.main(argv=[__file__], verbosity=2)
