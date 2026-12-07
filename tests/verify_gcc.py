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

# Volatile memory accesses keep all four byte/halfword operations visible for compression checks.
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
        # Give each compiler test independent sources, objects, and linked outputs with automatic cleanup.
        self.temp = tempfile.TemporaryDirectory()

        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)

    def run_tool(self, tool, *args, input=None, success=True):
        # Use the requested compiler install and optional separate binutils install.
        prefix = PREFIX if tool in ("gcc", "g++") else BINUTILS

        # Capture tool output under a fixed locale so diagnostics and attribute checks are stable.
        result = subprocess.run([str(prefix / "bin" / f"riscv-none-elf-{tool}"), *map(str, args)], input=input, capture_output=True, text=True, env={**os.environ, "LC_ALL": "C"})

        # Check the expected success/failure outcome before returning output for detailed assertions.
        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, "invalid input accepted")

        # Include stderr for negative tests because compiler diagnostics are emitted there.
        return result.stdout + (result.stderr if not success else "")

    def compile(self, source, arch, abi, name="test", extra=(), cpp=False):
        # Choose a named object so tests can retain independently compiled inputs.
        obj = self.directory / f"{name}.o"

        # Compile freestanding C or C++ for the exact ISA/ABI, with caller flags allowed to override optimization.
        self.run_tool("g++" if cpp else "gcc", f"-march={arch}", f"-mabi={abi}", "-Oz", "-ffreestanding", "-fno-builtin", "-x", "c++" if cpp else "c", *extra, "-c", "-", "-o", obj, input=source)

        # Return the generated object for instruction, attribute, or link inspection.
        return obj

    def test_wch_fast_integer_preservation(self):
        """Hardware-saved GPRs need no spill; every modified s register still does."""

        # Cover baseline and shipped variants, plus explicit Xwchc variants of each baseline.
        targets = set(BASELINE_ARCHITECTURES) | set(LIBRARY_TARGETS)
        targets |= {(arch + "_xwchc", abi) for arch, abi in BASELINE_ARCHITECTURES}

        # Exercise each unique ISA/ABI combination independently.
        for arch, abi in sorted(targets):
            if "zve" in arch:
                continue  # Exercised as an explicit rejection below.

            with self.subTest(arch=arch, abi=abi):
                # Separate software-saved registers from the registers preserved by WCH hardware interrupt entry.
                saved = ["s0", "s1"]
                hardware = ["ra", "t0", "t1", "t2", *[f"a{i}" for i in range(6)]]

                # Only full-register ABIs can clobber registers beyond the reduced RV32E set.
                if abi != "ilp32e":
                    saved += [f"s{i}" for i in range(2, 12)]
                    hardware += ["a6", "a7", "t3", "t4", "t5", "t6"]

                # Force GCC to consider every relevant register modified and retain its generated assembly.
                clobbers = ", ".join(f'"{register}"' for register in saved + hardware)
                source = ('__attribute__((interrupt("WCH-Interrupt-fast"))) '
                          'void irq(void) { __asm__ volatile ("" ::: ' + clobbers + '); }')
                obj = self.compile(source, arch, abi, extra=("-Werror=attributes", "-save-temps=obj"))
                assembly = obj.with_suffix(".s").read_text()

                # A fast ISR must use machine return and save/restore every modified software-preserved register.
                self.assertIn("mret", assembly)

                for register in saved:
                    self.assertRegex(assembly, rf"\bsw\s+{register},")
                    self.assertRegex(assembly, rf"\blw\s+{register},")

                # Hardware-preserved registers should not gain redundant software spills.
                for register in hardware:
                    # GCC reserves t0 for FCSR/large-frame handling, even though
                    # HPE also preserves it. Keeping this spill is intentional.
                    if register != "t0":
                        self.assertNotRegex(assembly, rf"\b[sl]w\s+{register},")

                # Reject an ordinary function return in the interrupt handler.
                self.assertNotRegex(assembly, r"\bret\b")

    def test_wch_fast_calls_and_large_frames(self):
        """Calls must return through mret, with stack locals and frame pointers intact."""

        # Force an out-of-line call and a stack frame larger than immediate addressing can directly cover.
        source = '''extern void use(volatile char *);
__attribute__((interrupt("WCH-Interrupt-fast"))) void irq(void) {
    volatile char buffer[8192];
    buffer[0] = 1;
    buffer[8191] = 2;
    use(buffer);
}'''

        # Check frame handling across baseline ABIs and debug, speed, and size optimization modes.
        for arch, abi in BASELINE_ARCHITECTURES:
            for optimization in ("-O0", "-O2", "-Oz"):
                with self.subTest(arch=arch, optimization=optimization):
                    # Enable frame pointers and potentially conflicting code-generation options to stress ISR prologues.
                    obj = self.compile(source, arch, abi, extra=(optimization, "-fno-omit-frame-pointer", "-save-temps=obj", "-Werror=attributes", "-msave-restore", "-frename-registers",))

                    # Inspect saved assembly rather than executing the interrupt handler.
                    assembly = obj.with_suffix(".s").read_text()

                    # Keep the real call, machine return, and frame-pointer save/restore, without normal-function save helpers.
                    self.assertRegex(assembly, r"\bcall\s+use")
                    self.assertIn("mret", assembly)
                    self.assertRegex(assembly, r"\bsw\s+s0,")
                    self.assertRegex(assembly, r"\blw\s+s0,")
                    self.assertNotRegex(assembly, r"\b[sl]w\s+ra,")
                    self.assertNotRegex(assembly, r"\btail\s+use|__riscv_save|__riscv_restore")

    def test_wch_fast_float_context(self):
        """Both FP data and rounding/exception state survive leaf and calling ISRs."""

        # Probe both explicit FP clobbers in a leaf ISR and caller-clobbered FP state around a function call.
        sources = (
            '__attribute__((interrupt("WCH-Interrupt-fast"))) void irq(void) '
            '{ __asm__ volatile ("" ::: "fa0", "fs0"); }',
            'extern void use(void); __attribute__((interrupt("WCH-Interrupt-fast"))) '
            'void irq(void) { use(); }',
        )

        # Require the same floating-point preservation with and without Xwchc.
        for source in sources:
            for suffix in ("", "_xwchc"):
                with self.subTest(source=source, suffix=suffix):
                    # Compile the single-precision ABI and keep assembly for register-level checks.
                    obj = self.compile(source, "rv32imafc" + suffix, "ilp32f", extra=("-save-temps=obj", "-Werror=attributes"))

                    # Choose the expected saved FP registers according to the leaf or calling probe.
                    assembly = obj.with_suffix(".s").read_text()
                    registers = ["fa0", "fs0"] if "asm" in source else [
                        *[f"ft{i}" for i in range(12)], *[f"fa{i}" for i in range(8)],
                    ]

                    # Require a matching store and load for every FP register whose value could change.
                    for register in registers:
                        self.assertRegex(assembly, rf"\bfsw\s+{register},")
                        self.assertRegex(assembly, rf"\bflw\s+{register},")

                    # Preserve FP rounding/exception state as well as data registers, then return as an ISR.
                    self.assertRegex(assembly, r"\bfrcsr\s+t0")
                    self.assertRegex(assembly, r"\bfscsr\s+t0")
                    self.assertIn("mret", assembly)

    def test_wch_fast_diagnostics(self):
        """Unsupported contexts and invalid ISR declarations must fail compilation."""

        # List invalid ISR declarations and unsupported contexts together with the expected user-facing reason.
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

        # Compile each invalid declaration with attribute warnings promoted to errors.
        for source, arch, abi, diagnostic in cases:
            with self.subTest(arch=arch, diagnostic=diagnostic):
                output = self.run_tool("gcc", f"-march={arch}", f"-mabi={abi}", "-Werror=attributes", "-x", "c", "-S", "-", "-o", os.devnull, input=source, success=False)

                # Require a clear diagnostic and explicitly rule out an internal compiler crash.
                self.assertIn(diagnostic, output)
                self.assertNotIn("internal compiler error", output)

        # Cover ISA contexts whose extra state is unsupported by the WCH fast interrupt convention.
        unsupported = {"rv32imac_zve64x", "rv32imac_zfinx", "rv32imac_xtheadint",
                       "rv32imac_zicfiss"}

        # Include any vector-enabled variants added to the shipped library matrix.
        unsupported.update(arch for arch, _ in LIBRARY_TARGETS if "zve" in arch)

        # Require each unsupported ISA to be rejected without an internal compiler error.
        for arch in sorted(unsupported):
            with self.subTest(arch=arch):
                output = self.run_tool("gcc", f"-march={arch}", "-mabi=ilp32", "-x", "c", "-S", "-", "-o", os.devnull, input='__attribute__((interrupt("WCH-Interrupt-fast"))) void irq(void) {}', success=False)

                self.assertIn("WCH-Interrupt-fast requires RV32", output)
                self.assertNotIn("internal compiler error", output)

    def test_wch_fast_cxx_lto_and_standard_interrupt(self):
        """LTO keeps the ISR convention; standard machine handlers still save GPRs."""

        # Compare fast and standard interrupt conventions after a real C++/C LTO link for every baseline ABI.
        for arch, abi in BASELINE_ARCHITECTURES:
            with self.subTest(arch=arch):
                # Keep both handlers externally visible so LTO cannot discard the functions being compared.
                source = '''extern "C" void use(void);
extern "C" __attribute__((interrupt("WCH-Interrupt-fast"), used))
void irq(void) { use(); }
extern "C" __attribute__((interrupt("machine"), used))
void standard(void) { use(); }'''
                # Compile ISR definitions and a non-inlined callee separately to preserve a real call through LTO.
                implementation = self.compile(source, arch, abi, "irq", ("-flto", "-Werror=attributes"), cpp=True)
                callee = self.compile('volatile unsigned counter; ' '__attribute__((noinline)) void use(void) { counter++; }', arch, abi, "callee", ("-flto",))

                # Link the LTO objects before inspecting the two interrupt conventions.
                linked = self.directory / "interrupt.elf"

                self.run_tool("gcc", f"-march={arch}", f"-mabi={abi}", "-Oz", "-flto", "-nostdlib", "-Wl,-e,irq", implementation, callee, "-o", linked)

                # Separate the linked handlers' disassembly before checking their register-save conventions.
                dump = self.run_tool("objdump", "-d", linked)
                fast = dump.split("<irq>:")[1].split("\n\n")[0]
                standard = dump.split("<standard>:")[1].split("\n\n")[0]

                # Both handlers must machine-return, but only the standard handler must spill the hardware-saved return address.
                self.assertIn("mret", fast)
                self.assertIn("mret", standard)
                self.assertNotRegex(fast, r"\bsw\s+ra,")
                self.assertRegex(standard, r"\bsw\s+ra,")

    def test_macros_and_arch_attributes(self):

        # Compare baseline, unversioned Xwchc, and explicitly versioned Xwchc ISA spellings.
        for arch, abi in BASELINE_ARCHITECTURES:

            for extension in ("", "_xwchc", "_xwchc1p0"):

                with self.subTest(arch=arch + extension, abi=abi):

                    # Query preprocessor feature macros using the requested architecture and ABI.
                    macros = self.run_tool("gcc", f"-march={arch}{extension}", f"-mabi={abi}", "-dM", "-E", "-x", "c", "-", input="")

                    # Xwchc must define itself and implied Zca; the baseline must not advertise the vendor extension.
                    if extension:
                        self.assertIn("#define __riscv_xwchc 1000000", macros)
                        self.assertIn("#define __riscv_zca 1000000", macros)
                    else:
                        self.assertNotIn("__riscv_xwchc", macros)

                    # Compile real code and inspect ELF attributes independently of preprocessor feature reporting.
                    obj = self.compile(LOAD_STORE, arch + extension, abi)
                    attributes = self.run_tool("readelf", "-A", obj)

                    # The object must advertise Xwchc exactly when the caller requested it.
                    self.assertEqual("xwchc1p0" in attributes, bool(extension))

    def test_assembler_compression_and_baseline_isolation(self):

        # Compile identical memory operations with and without the extension for each baseline ABI.
        for arch, abi in BASELINE_ARCHITECTURES:

            with self.subTest(arch=arch):

                # Build paired objects and inspect explicit, non-alias disassembly.
                baseline = self.compile(LOAD_STORE, arch, abi, name="baseline")
                vendor = self.compile(LOAD_STORE, arch + "_xwchc", abi, name="vendor")
                plain = self.run_tool("objdump", "-d", "-Mno-aliases", baseline)
                compressed = self.run_tool("objdump", "-d", "-Mno-aliases", vendor)

                # Baseline code must contain no vendor compressed instructions.
                self.assertNotIn("qk.c.", plain)

                # Require compression for all four supported byte/halfword load/store operations.
                for instruction in ("lbu", "lhu", "sb", "sh"):
                    self.assertIn("qk.c." + instruction, compressed)

                # Extract .text alone from both objects so ELF metadata does not affect the size comparison.
                for obj in (vendor, baseline):
                    binary = obj.with_suffix(".bin")

                    self.run_tool("objcopy", "-O", "binary", "-j", ".text", obj, binary)

                vendor_bytes = vendor.with_suffix(".bin").read_bytes()
                baseline_bytes = baseline.with_suffix(".bin").read_bytes()

                # Confirm vendor compression reduces actual code bytes, not just disassembly spelling.
                self.assertLess(len(vendor_bytes), len(baseline_bytes))

    def test_invalid_architectures(self):

        # Pair unsupported or conflicting Xwchc ISA strings with their required diagnostics.
        for arch, abi, message in (
            ("rv64ic_xwchc", "lp64", "xwchc requires rv32"),
            ("rv32imafdc_xwchc", "ilp32d", "xwchc conflicts with d"),
            ("rv32ic_zcb_xwchc", "ilp32", "xwchc conflicts with zcb"),
            ("rv32ic_xw", "ilp32", "xw"),
        ):

            with self.subTest(arch=arch):

                # Compile a minimal declaration so rejection is attributable to ISA selection.
                output = self.run_tool("gcc", f"-march={arch}", f"-mabi={abi}", "-S", "-x", "c", "-", "-o", os.devnull, input="int value;", success=False)

                # Check the specific architecture error rather than merely accepting any nonzero exit.
                self.assertIn(message, output)

    def test_multilib_and_libgcc_link(self):

        # Use 64-bit division to force a real libgcc helper into each linked RV32 output.
        source = "unsigned long long _start(unsigned long long a, unsigned long long b) { return a / b; }"
        multilibs = self.run_tool("gcc", "-print-multi-lib").strip().splitlines()

        # Require the compiler's advertised multilib count to match the shipped matrix.
        self.assertEqual(len(multilibs), len(LIBRARY_TARGETS))
        # Track resolved library files to detect accidental sharing between distinct variants.
        selected = set()

        # Exercise selection and linking for every shipped architecture/ABI.
        for arch, abi in LIBRARY_TARGETS:

            with self.subTest(arch=arch):

                # Use the same ISA/ABI flags for directory queries, object compilation, and the final link.
                options = [f"-march={arch}", f"-mabi={abi}"]

                # Query GCC's canonical multilib directory instead of deriving it from the ISA spelling.
                directory = self.run_tool("gcc", *options, "-print-multi-directory").strip()

                # Additional CSR and fence extensions must reuse the same compatible library variant.
                augmented = self.run_tool("gcc", f"-march={arch}_zicsr_zifencei", f"-mabi={abi}", "-print-multi-directory",).strip()

                # Reject selection changes caused only by those supported additional extensions.
                self.assertEqual(directory, augmented)

                # Resolve the actual libgcc path selected by this compiler invocation.
                library = Path(self.run_tool("gcc", *options, "-print-libgcc-file-name").strip()).resolve()

                # Require an existing, unique library for this variant before inspecting its contents.
                self.assertTrue(library.is_file(), str(library))
                self.assertNotIn(library, selected, "distinct targets reused the same libgcc")

                # Remember the resolved file so later variants cannot silently reuse it.
                selected.add(library)

                # Require non-default variants to reside under their selected multilib path; only rv32imac is default.
                if directory != ".":
                    self.assertIn("/" + directory + "/", library.as_posix())
                else:
                    self.assertEqual((arch, abi), ("rv32imac", "ilp32"))

                # Compile the division probe to obtain the compiler's canonical requested ELF ISA attributes.
                obj = self.compile(source, arch, abi)

                # Use the probe's emitted architecture as the compatibility reference for all libgcc members.
                requested = archive_architectures(self.run_tool("readelf", "-A", obj))[
                    0
                ]

                # Inspect archive-member ISA attributes, including members not pulled into this particular link.
                attributes = self.run_tool("readelf", "-A", library)
                actual = archive_architectures(attributes)

                # Require architecture metadata to exist rather than passing a vacuous compatibility check.
                self.assertTrue(actual)

                # Every archive member must require no extensions beyond the requested object's ISA.
                for member_arch in set(actual):
                    self.assertLessEqual(extensions(member_arch), extensions(requested))

                # Vendor-library attributes must agree with the selected variant.
                self.assertEqual("xwchc" in attributes, "xwchc" in arch)
                # Link the helper-dependent probe with only libgcc, without libc or startup files.
                linked = self.directory / "linked.elf"

                self.run_tool("gcc", *options, "-nostdlib", "-Wl,-e,_start", obj, "-lgcc", "-o", linked)

                # Confirm the final ELF contains the division helper, proving this was a real archive link.
                self.assertIn("__udivdi3", self.run_tool("nm", linked))

    def test_cxx_and_lto(self):
        # Generate a byte load through a C++ template and expose it to a separate C caller.
        source = """template<class T> T read_value(const volatile T *p) { return p[3]; }
extern "C" unsigned load(const volatile unsigned char *p) { return read_value(p); }
"""

        # Provide an entry point that keeps the C++ implementation reachable during linking.
        caller = "extern unsigned load(const volatile unsigned char *); unsigned _start(const volatile unsigned char *p) { return load(p); }"

        # Exercise cross-language linking both normally and through LTO for every baseline ISA.
        for arch, abi in BASELINE_ARCHITECTURES:

            for lto in (False, True):

                with self.subTest(arch=arch, lto=lto):

                    # Toggle only LTO so both paths should retain the same vendor instruction behavior.
                    flags = ("-flto",) if lto else ()

                    # Compile the C++ implementation separately with Xwchc enabled.
                    implementation = self.compile(source, arch + "_xwchc", abi, "cxx", flags, cpp=True)

                    # Compile the matching C caller and select a fresh final ELF path.
                    entry = self.compile(caller, arch + "_xwchc", abi, "entry", flags)
                    linked = self.directory / "cxx.elf"

                    # Link through the C++ driver with libgcc but no board-specific runtime.
                    self.run_tool("g++", f"-march={arch}_xwchc", f"-mabi={abi}", "-Oz", *flags, "-nostdlib", "-Wl,-e,_start", entry, implementation, "-lgcc", "-o", linked)

                    # Require the vendor byte-load instruction to survive compilation and linking, including LTO.
                    self.assertIn("qk.c.lbu", self.run_tool("objdump", "-d", "-Mno-aliases", linked))

    def test_implied_zca_and_function_target(self):

        # Request Xwchc without c explicitly to verify its implied compressed-instruction dependency.
        obj = self.compile(LOAD_STORE, "rv32i_xwchc", "ilp32")
        attributes = self.run_tool("readelf", "-A", obj)

        # The ELF must record both implied Zca and the requested vendor extension.
        self.assertIn("zca1p0", attributes)
        self.assertIn("xwchc1p0", attributes)

        # Enable Xwchc for one function while keeping the surrounding translation unit at the baseline ISA.
        source = """__attribute__((target("arch=+xwchc")))
unsigned enabled(const volatile unsigned char *p) { return p[3]; }
unsigned baseline(const volatile unsigned char *p) { return p[3]; }
"""

        # Compile and split disassembly by function to detect target-option leakage.
        obj = self.compile(source, "rv32ic", "ilp32")
        dump = self.run_tool("objdump", "-d", "-Mno-aliases", obj)
        enabled = dump.split("<enabled>:")[1].split("\n\n")[0]
        baseline = dump.split("<baseline>:")[1].split("\n\n")[0]

        # Only the explicitly enabled function may contain vendor compressed instructions.
        self.assertIn("qk.c.lbu", enabled)
        self.assertNotIn("qk.c.", baseline)


if __name__ == "__main__":
    # Select installed compiler and optional binutils roots for these real-tool integration checks.
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--prefix", required=True, type=Path)
    parser.add_argument("--binutils-prefix", type=Path)

    args = parser.parse_args()
    PREFIX = args.prefix.resolve()
    BINUTILS = args.binutils_prefix.resolve() if args.binutils_prefix else PREFIX

    # Run the suite after consuming tool-path arguments so unittest receives only its own options.
    unittest.main(argv=[__file__], verbosity=2)
