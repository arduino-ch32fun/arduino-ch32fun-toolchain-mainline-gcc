"""Check provenance before reusing target libraries in a static host build."""

import hashlib
import json
from pathlib import Path
import sys
import subprocess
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

            # Exercise real Git validation with overlapping patches and a newly
            # added file. Independent reverse checks would reject the first patch.
            series = {}
            revisions = {}

            for component in ("gcc", "picolibc"):

                prepared = build / "src" / component

                prepared.mkdir(parents=True)
                builder.run("git", "init", "--quiet", prepared)
                (prepared / "example").write_text("original\n")
                builder.run("git", "add", "example", cwd=prepared)
                builder.run("git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--quiet", "-m", "base", cwd=prepared)

                # Use actual commit IDs in the manifest so revision checking stays real.
                revisions[component] = builder.output("git", "rev-parse", "HEAD", cwd=prepared)
                sources[component]["revision"] = revisions[component]
                series[component] = []

                for number, (before, after) in enumerate((("original", "first"), ("first", "second"))):

                    patch_file = root / f"{component}-{number}.patch"
                    content = f"diff --git a/example b/example\n--- a/example\n+++ b/example\n@@ -1 +1 @@\n-{before}\n+{after}\n"

                    # The first patch also adds an untracked source file, as GCC's
                    # patches do. Validation must include it in the temporary index.
                    if number == 0:
                        content += "diff --git a/added b/added\nnew file mode 100644\n--- /dev/null\n+++ b/added\n@@ -0,0 +1 @@\n+added content\n"

                    patch_file.write_text(content)
                    builder.run("git", "apply", patch_file, cwd=prepared)
                    series[component].append(patch_file)

            # Refresh the manifests after assigning the real source revisions.
            for directory in (build, source):
                (directory / "manifest.json").write_text(json.dumps(base))

            previous["base_manifest_sha256"] = hashlib.sha256((source / "manifest.json").read_bytes()).hexdigest()
            real_output = builder.output
            prepared = build / "src/picolibc"
            status_before = real_output("git", "status", "--porcelain", cwd=prepared)
            index_before = (prepared / ".git/index").read_bytes()

            def output(*args, **kwargs):
                # Keep Git queries real while replacing only compiler queries.
                if args[0] == "git":
                    return real_output(*args, **kwargs)

                # Model a compiler with one default multilib and the expected versioned C++ header directory.
                return "16.2.0" if args[-1] == "-dumpversion" else "."

            # Limit the matrix to one variant and intercept source/compiler queries without bypassing reuse checks.
            with (
                patch.object(builder, "inputs", return_value=sources),
                patch.object(builder, "patches", side_effect=lambda component: series[component]),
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

                # Successful validation must leave both working files and the
                # original index intact; only its disposable index is reversed.
                self.assertEqual(real_output("git", "status", "--porcelain", cwd=prepared), status_before)
                self.assertEqual((prepared / ".git/index").read_bytes(), index_before)
                self.assertEqual((prepared / "example").read_text(), "second\n")

                # A damaged patch result must still fail before profile reuse.
                (prepared / "example").write_text("damaged\n")

                with self.assertRaises(subprocess.CalledProcessError):
                    build_profiles.build_profiles(build, 36, reuse=source)

                # Failure must also leave the real source and index untouched.
                self.assertEqual((prepared / "example").read_text(), "damaged\n")
                self.assertEqual((prepared / ".git/index").read_bytes(), index_before)
