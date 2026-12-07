"""Check provenance before reusing target libraries in a static host build."""

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build_profiles

builder = build_profiles.builder


class ReuseTests(unittest.TestCase):
    """Exercise reuse with a small installed-library fixture and mocked compiler
    queries; incompatible inputs must fail before files are copied."""

    def test_reuse_checks_settings_and_records_files(self):
        
        with tempfile.TemporaryDirectory() as temporary:

            root = Path(temporary)

            build, source = root / "new", root / "old"

            sources = {
                name: {"revision": "pin", "patches": []}
                for name in ("gcc", "binutils", "picolibc")
            }

            base = {
                "libc": "picolibc",
                "static_host": True,
                "sources": sources,
                "multilib": builder.MULTILIB,
                "compiler_matrix": builder.COMPILER_MATRIX,
                "libc_options": builder.picolibc_options(),
                "libstdcxx_options": builder.LIBSTDCXX_OPTIONS,
            }

            for directory in (build, source):

                directory.mkdir()

                (directory / "manifest.json").write_text(json.dumps(base))

            prefix = build / "install"

            for name in ("bin/riscv-none-elf-gcc", "riscv-none-elf/lib/libstdc++.a"):

                path = prefix / name

                path.parent.mkdir(parents=True, exist_ok=True)

                path.touch()

            previous = {
                "base_manifest_sha256": hashlib.sha256(
                    (source / "manifest.json").read_bytes()
                ).hexdigest(),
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

            origin = source / "install/riscv-none-elf/picolibc/multi"

            for name in ("libc.a", "libm.a", "libstdc++.a", "libsupc++.a", "crt0.o"):

                path = origin / "lib" / name

                path.parent.mkdir(parents=True, exist_ok=True)

                path.write_bytes(b"archive fixture")

            header = origin / "include/c++/16.2.0/riscv-none-elf/bits/c++config.h"

            header.parent.mkdir(parents=True)

            header.write_text("// configuration")

            def output(*args, **kwargs):
                if args[0] == "git":
                    return "pin"

                return "16.2.0" if args[-1] == "-dumpversion" else "."

            with (
                patch.object(builder, "inputs", return_value=sources),
                patch.object(builder, "patches", return_value=[]),
                patch.object(builder, "output", side_effect=output),
                patch.object(
                    builder,
                    "TARGETS",
                    [
                        {
                            "arch": "rv32imac",
                            "abi": "ilp32",
                            "multi_thread_required": True,
                        }
                    ],
                ),
            ):

                wrong = dict(previous, cflags=["-O2"])

                (source / "profiles-manifest.json").write_text(json.dumps(wrong))

                with self.assertRaisesRegex(RuntimeError, "differs in cflags"):
                    build_profiles.build_profiles(build, 36, reuse=source)

                self.assertFalse((build / "profiles-manifest.json").exists())

                (source / "profiles-manifest.json").write_text(json.dumps(previous))

                build_profiles.build_profiles(build, 36, reuse=source)

                inventory = json.loads(
                    (build / "reused-profile-files.json").read_text()
                )

                self.assertEqual(
                    inventory["lib/libc.a"]["sha256"],
                    hashlib.sha256(b"archive fixture").hexdigest(),
                )
                
                self.assertFalse((prefix / "bin/riscv-none-elf-gcc-multi").exists())
