#!/usr/bin/env python3
"""Integration tests for built binutils; no DejaGNU dependency.

python3 tests/verify_binutils.py --objdir build/obj/binutils --srcdir build/src/binutils
"""

import argparse
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


class XwchcTests(unittest.TestCase):
    """Run the built assembler/linker and compare encodings and operand rejection.

    These checks validate tool output; they do not execute instructions on a chip."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()

        self.addCleanup(self.temp.cleanup)

        self.directory = Path(self.temp.name)

    def tool(self, name, *args):
        paths = {
            "as": "gas/as-new",
            "objdump": "binutils/objdump",
            "objcopy": "binutils/objcopy",
            "readelf": "binutils/readelf",
            "ld": "ld/ld-new",
        }

        return subprocess.run(
            [str(OBJDIR / paths[name]), *map(str, args)],
            text=True,
            capture_output=True,
            env={**os.environ, "LC_ALL": "C"},
        )

    def assemble(self, text, arch="rv32ic_xwchc", success=True, name="test"):
        source = self.directory / f"{name}.s"

        obj = source.with_suffix(".o")

        source.write_text(text + "\n")

        result = self.tool("as", f"-march={arch}", "-o", obj, source)

        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, "invalid input was accepted")

        return obj, result

    def binary(self, obj):
        dest = obj.with_suffix(".bin")

        result = self.tool("objcopy", "-O", "binary", "-j", ".text", obj, dest)

        self.assertEqual(result.returncode, 0, result.stderr)

        return dest.read_bytes()

    def test_proposal_fixtures(self):
        """Run the proposal's exact disassembly and error-output expectations."""

        fixtures = SRCDIR / "gas/testsuite/gas/riscv"

        for name in ("x-wchc", "x-wchc-norvc", "x-wchc-fail"):
            with self.subTest(name=name):

                failure = name.endswith("fail")

                obj, result = self.assemble(
                    (fixtures / f"{name}.s").read_text(), success=not failure
                )

                if failure:
                    actual = result.stderr
                else:
                    result = self.tool("objdump", "-d", "-Mno-aliases", obj)

                    self.assertEqual(result.returncode, 0, result.stderr)

                    actual = result.stdout

                expected = (fixtures / f"{name}.{'l' if failure else 'd'}").read_text()

                patterns = [
                    line
                    for line in expected.splitlines()
                    if line.strip() and not line.startswith("#")
                ]

                lines = [line for line in actual.splitlines() if line.strip()]

                self.assertEqual(len(lines), len(patterns), actual)

                for pattern, line in zip(patterns, lines):
                    self.assertRegex(line, "^" + pattern + "$", actual)

    def test_spacemit_handlers_survive_xwchc_rebase(self):
        """Retain 2.47's vendor operands beside the rebased Xwchc cases."""

        fixtures = SRCDIR / "gas/testsuite/gas/riscv"

        for name, arch in (
            ("x-smt-vdot", "rv64gcv_xsmtvdot"),
            ("x-smt-vdot-ii", "rv64gcv_xsmtvdotii"),
        ):
            with self.subTest(name=name):
                obj, _ = self.assemble((fixtures / f"{name}.s").read_text(), arch)
                result = self.tool("objdump", "-dr", obj)
                self.assertEqual(result.returncode, 0, result.stderr)

                # Compare upstream's complete disassembly, including encoded bytes.
                patterns = [
                    line for line in (fixtures / f"{name}.d").read_text().splitlines()
                    if line.strip() and not line.startswith("#")
                ]
                lines = [line for line in result.stdout.splitlines() if line.strip()]
                self.assertEqual(len(lines), len(patterns), result.stdout)
                for pattern, line in zip(patterns, lines):
                    self.assertRegex(line, "^" + pattern + "$", result.stdout)

    def test_all_registers_and_offsets(self):
        """Exhaust the legal compact-register/immediate space, explicit and alias forms."""

        explicit, aliases, expected = [], [], bytearray()

        for mnemonic, base, halfword in (
            ("lbu", 0x2000, False),
            ("lhu", 0x2002, True),
            ("sb", 0xA000, False),
            ("sh", 0xA002, True),
        ):
            for reg in range(8, 16):

                for address in range(8, 16):
                    for offset in range(
                        0, 64 if halfword else 32, 2 if halfword else 1
                    ):

                        instruction = f"{mnemonic} x{reg},{offset}(x{address})"

                        explicit.append("qk.c." + instruction)

                        aliases.append(instruction)

                        word = base | ((reg - 8) << 2) | ((address - 8) << 7)

                        word |= ((offset >> (5 if halfword else 0)) & 1) << 12

                        word |= ((offset >> 3) & 3) << 10 | ((offset >> 1) & 3) << 5

                        expected.extend(word.to_bytes(2, "little"))

                for offset in range(0, 32 if halfword else 16, 2 if halfword else 1):

                    explicit.append(f"qk.c.{mnemonic}sp x{reg},{offset}(sp)")

                    aliases.append(f"{mnemonic} x{reg},{offset}(sp)")

                    word = {"lbu": 0x8000, "lhu": 0x8020, "sb": 0x8040, "sh": 0x8060}[
                        mnemonic
                    ]

                    word |= (reg - 8) << 2

                    word |= (
                        (((offset >> 1) & 7) << 8 | ((offset >> 4) & 1) << 7)
                        if halfword
                        else offset << 7
                    )

                    expected.extend(word.to_bytes(2, "little"))

        self.assertEqual(len(explicit), 8704)

        for arch in ("rv32ic_xwchc", "rv32ec_xwchc"):
            for instructions in (explicit, aliases):
                with self.subTest(arch=arch, explicit=instructions is explicit):

                    obj, _ = self.assemble("\n".join(instructions), arch)

                    self.assertEqual(self.binary(obj), bytes(expected))

                    dump = self.tool("objdump", "-d", "-Mno-aliases,numeric", obj)

                    self.assertEqual(dump.returncode, 0, dump.stderr)

                    decoded = re.findall(r"\b(qk\.c\.\w+)\s+([^\n]+)", dump.stdout)

                    normalized = [
                        m + " " + operands.replace("x2)", "sp)")
                        for m, operands in decoded
                    ]

                    self.assertEqual(normalized, explicit)

    def test_invalid_operands_and_fallback(self):
        cases = []

        for mnemonic, maximum, stride in (
            ("lbu", 31, 1),
            ("sb", 31, 1),
            ("lhu", 62, 2),
            ("sh", 62, 2),
        ):

            for register in (0, 7, 16, 31):
                cases += [
                    (mnemonic, f"x{register},0(x8)"),
                    (mnemonic, f"x8,0(x{register})"),
                ]

            for offset in (-1, maximum + stride, *([1] if stride == 2 else [])):
                cases.append((mnemonic, f"x8,{offset}(x8)"))

            for offset in (
                -1,
                16 if stride == 1 else 32,
                *([1] if stride == 2 else []),
            ):
                cases.append((mnemonic + "sp", f"x8,{offset}(sp)"))

        for mnemonic, operands in cases:
            with self.subTest(instruction=f"{mnemonic} {operands}"):

                self.assemble(f"qk.c.{mnemonic} {operands}", success=False)

                obj, _ = self.assemble(f"{mnemonic.removesuffix('sp')} {operands}")

                self.assertEqual(len(self.binary(obj)), 4)

    def test_extension_and_option_gates(self):
        for arch in ("rv32ic", "rv64ic_xwchc"):
            self.assemble("qk.c.lbu x8,0(x8)", arch, success=False)

        for arch in ("rv32imafdc_xwchc", "rv32ic_zcb_xwchc"):

            _, result = self.assemble("nop", arch, success=False)

            self.assertIn("conflict", result.stderr)

        obj, _ = self.assemble("lbu x8,0(x8)", "rv32ic")

        self.assertEqual(len(self.binary(obj)), 4)

        obj, _ = self.assemble("""lbu x8,0(x8)
.option push
.option norvc
lbu x8,0(x8)
.option pop
lbu x8,0(x8)
.option arch,rv32ic
lbu x8,0(x8)
.option arch,+xwchc
lbu x8,0(x8)""")

        self.assertEqual(
            self.binary(obj), bytes.fromhex("0020034404000020034404000020")
        )

    def test_link_and_attributes(self):
        vendor, _ = self.assemble(".global _start\n_start: lbu x8,0(x8)", name="vendor")

        baseline, _ = self.assemble("nop", "rv32ic", name="baseline")

        linked = self.directory / "linked.elf"

        result = self.tool("ld", "-m", "elf32lriscv", "-o", linked, vendor, baseline)

        self.assertEqual(result.returncode, 0, result.stderr)

        attributes = self.tool("readelf", "-A", linked)

        self.assertEqual(attributes.returncode, 0, attributes.stderr)
        self.assertIn("xwchc1p0", attributes.stdout)

        dump = self.tool("objdump", "-d", "-Mno-aliases", linked)

        self.assertEqual(dump.returncode, 0, dump.stderr)
        self.assertIn("qk.c.lbu", dump.stdout)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--objdir", type=Path, required=True)
    parser.add_argument("--srcdir", type=Path, required=True)

    args = parser.parse_args()

    OBJDIR, SRCDIR = args.objdir.resolve(), args.srcdir.resolve()

    unittest.main(argv=[__file__], verbosity=2)
