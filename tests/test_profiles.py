"""Check provenance before reusing target libraries in a static host build."""

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

# Import the real profile orchestrator and patch only its external build/query boundaries.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build_profiles

# Use the exact builder module referenced by build_profiles so mocks affect the code under test.
builder = build_profiles.builder


class ReuseTests(unittest.TestCase):
    """Exercise reuse with a small installed-library fixture and mocked compiler
    queries; incompatible inputs must fail before files are copied."""

    def test_reuse_checks_settings_and_records_files(self):

        # Keep the donor and recipient installations separate from real toolchain outputs.
        with tempfile.TemporaryDirectory() as temporary:

            root = Path(temporary)
            build, source = root / "new", root / "old"

            # Use a shared synthetic pin identity; this test checks reuse policy rather than Git operations.
            sources = {
                name: {"revision": "pin", "patches": []}
                for name in ("gcc", "binutils", "picolibc")
            }

            # Describe a completed single-profile static build with the current matrix and library options.
            base = {
                "libc": "picolibc",
                "static_host": True,
                "sources": sources,
                "multilib": builder.MULTILIB,
                "compiler_matrix": builder.COMPILER_MATRIX,
                "libc_options": builder.picolibc_options(),
                "libstdcxx_options": builder.LIBSTDCXX_OPTIONS,
            }

            # Give donor and recipient matching base manifests so later failures isolate the changed profile setting.
            for directory in (build, source):

                directory.mkdir()
                (directory / "manifest.json").write_text(json.dumps(base))

            # Create the recipient compiler/runtime markers required before adding another profile.
            prefix = build / "install"

            # Only existence matters here because compiler queries are mocked below.
            for name in ("bin/riscv-none-elf-gcc", "riscv-none-elf/lib/libstdc++.a"):

                path = prefix / name

                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()

            # Bind donor profile settings to its exact base-manifest bytes, as a real producer does.
            previous = {
                "base_manifest_sha256": hashlib.sha256((source / "manifest.json").read_bytes()).hexdigest(),
                "sources": sources,
                "multilib": builder.MULTILIB,
                "compiler_matrix": builder.COMPILER_MATRIX,
                "profiles": {
                    "single": builder.picolibc_options(),
                    "multi": builder.picolibc_options("multi"),
                },
                "cflags": builder.PICOLIBC_CFLAGS,
                "libstdcxx_options": builder.LIBSTDCXX_OPTIONS,
            }

            # Construct the donor's multi-profile library directory using the real installation layout.
            origin = source / "install/riscv-none-elf/picolibc/multi"

            # Provide every required runtime file with recognizable contents for the copied-file checksum assertion.
            for name in ("libc.a", "libm.a", "libstdc++.a", "libsupc++.a", "crt0.o"):

                path = origin / "lib" / name

                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"archive fixture")

            # Supply the ABI-specific C++ configuration header required by donor validation.
            header = origin / "include/c++/16.2.0/riscv-none-elf/bits/c++config.h"

            header.parent.mkdir(parents=True)
            header.write_text("// configuration")

            def output(*args, **kwargs):
                # Report the synthetic prepared-source revision when the orchestrator checks provenance.
                if args[0] == "git":
                    return "pin"

                # Model a compiler with one default multilib and the expected versioned C++ header directory.
                return "16.2.0" if args[-1] == "-dumpversion" else "."

            # Limit the matrix to one variant and intercept source/compiler queries without bypassing reuse checks.
            with (
                patch.object(builder, "inputs", return_value=sources),
                patch.object(builder, "patches", return_value=[]),
                patch.object(builder, "output", side_effect=output),
                patch.object(builder, "TARGETS", [{"arch": "rv32imac", "abi": "ilp32", "multi_thread_required": True,}]),
            ):

                # Change only the donor optimization flags so the rejection has one precise cause.
                wrong = dict(previous, cflags=["-O2"])

                (source / "profiles-manifest.json").write_text(json.dumps(wrong))

                # Require incompatible target settings to fail before a recipient profile manifest is written.
                with self.assertRaisesRegex(RuntimeError, "differs in cflags"):
                    build_profiles.build_profiles(build, 36, reuse=source)

                # Confirm rejection left no accepted profile identity that a later run could mistake for valid input.
                self.assertFalse((build / "profiles-manifest.json").exists())
                # Restore compatible donor settings and exercise the successful copy path.
                (source / "profiles-manifest.json").write_text(json.dumps(previous))
                build_profiles.build_profiles(build, 36, reuse=source)

                # Read the produced inventory to verify it records the actual copied file bytes.
                inventory = json.loads((build / "reused-profile-files.json").read_text())

                # The libc digest must correspond to the donor payload, proving the copied file is represented in provenance.
                self.assertEqual(inventory["lib/libc.a"]["sha256"], hashlib.sha256(b"archive fixture").hexdigest())

                # Static releases must not gain Python-dependent profile launchers during reuse.
                self.assertFalse((prefix / "bin/riscv-none-elf-gcc-multi").exists())
