"""Check the boundary between shared target libraries and host-only builds."""

import hashlib
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

# Locate the real cross-build script while routing generated files into temporary test roots.
ROOT = Path(__file__).resolve().parents[1]

# Import the same builder module that the cross-build script uses so command mocks apply to both.
sys.path.insert(0, str(ROOT / 'scripts'))
import build as builder


class CrossReleaseTests(unittest.TestCase):
    """Model host installation separately from target data to catch accidental rebuilds
    and overwrites without needing foreign-host compilers."""

    def exercise(self, *, changed=False, corrupt_install=False, system='windows_amd64'):

        # Create a miniature shared installation and recipient build without invoking a cross compiler.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shared = root / 'shared'

            shared.mkdir()

            # Record the producer inputs that the cross-build must match.
            base = {
                'sources': {}, 'compiler_matrix': builder.COMPILER_MATRIX,
                'multilib': builder.MULTILIB,
                'libc_options': builder.picolibc_options('single'),
                'libstdcxx_options': builder.LIBSTDCXX_OPTIONS,
                'picolibc_cflags': builder.PICOLIBC_CFLAGS,
            }

            (shared / 'manifest.json').write_text(json.dumps(base))

            # Tie the profile manifest to the shared base bytes, matching the producer's provenance contract.
            profiles = {
                'profiles': {'multi': builder.picolibc_options('multi')},
                'base_manifest_sha256': hashlib.sha256((shared / 'manifest.json').read_bytes()).hexdigest(),
            }

            (shared / 'profiles-manifest.json').write_text(json.dumps(profiles))

            # Mix reusable target data with forbidden Linux executables and host-specific linker scripts.
            files = {
                'riscv-none-elf/lib/libc.a': b'libc',
                'riscv-none-elf/lib/ldscripts/elf32briscv.x': b'producer search paths',
                'riscv-none-elf/picolibc/multi/lib/libstdc++.a': b'multi-cxx',
                'lib/gcc/riscv-none-elf/16.2.0/libgcc.a': b'libgcc',
                'riscv-none-elf/bin/as': b'Linux executable',  # Host tools must not be reused in a Windows package.
                'lib/gcc/riscv-none-elf/16.2.0/plugin/host.so': b'Linux plugin',  # Host plugins must be rebuilt too.
            }

            # Materialize recognizable fixture payloads so copy and overwrite decisions are observable.
            for name, data in files.items():
                path = shared / 'install' / name

                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)

            def prepare(build, manifest):
                # Stand in for source preparation by recording the accepted manifest; patching is covered separately.
                build.mkdir(parents=True)
                (build / 'manifest.json').write_text(json.dumps(manifest))

            def command(*args, **kwargs):

                # Simulate binutils installing new linker scripts with recipient-specific search paths.
                if 'install' in args and kwargs['cwd'].name == 'binutils':

                    script = root / f'build/cross-{system}/install/riscv-none-elf/lib/ldscripts/elf32briscv.x'

                    # The donor linker script must not have been copied before the recipient installs its own.
                    self.assertFalse(script.exists())
                    script.parent.mkdir(parents=True)
                    script.write_bytes(b'host search paths')

                # Optionally simulate a host install overwriting target libc to exercise the post-install inventory check.
                if corrupt_install and 'install-gcc' in args:

                    path = root / f'build/cross-{system}/install/riscv-none-elf/lib/libc.a'

                    path.write_bytes(b'overwritten')

            # Run the actual orchestration as Linux while substituting source preparation, compiler queries, and make.
            with (
                patch.object(sys, 'platform', 'linux'),
                patch.object(builder, 'ROOT', root),
                patch.object(builder, 'inputs', return_value={'changed': True} if changed else {}),
                patch.object(builder, 'prepare', side_effect=prepare),
                patch.object(builder, 'run', side_effect=command) as commands,
                patch.object(builder, 'output', return_value='16.2.0'),
                patch.object(sys, 'argv', ['cross-release.py', '--system', system, '--shared', str(shared)]),
            ):

                # Execute the command-line entry point with the requested host and synthetic shared installation.
                runpy.run_path(str(ROOT / 'ci/cross-release.py'), run_name='__main__')

            # Inspect the resulting foreign-host tree after successful orchestration.
            prefix = root / f'build/cross-{system}/install'

            # Shared target-library contents must survive the host build unchanged.
            self.assertEqual((prefix / 'riscv-none-elf/lib/libc.a').read_bytes(), b'libc')

            # Linker scripts must come from the recipient binutils installation, not the shared producer.
            self.assertEqual((prefix / 'riscv-none-elf/lib/ldscripts/elf32briscv.x').read_bytes(), b'host search paths')

            # Check that provenance lists copied target data while excluding regenerated host-specific scripts.
            inventory = json.loads((prefix.parent / 'reused-profile-files.json').read_text())

            self.assertNotIn('riscv-none-elf/lib/ldscripts/elf32briscv.x', inventory)
            self.assertIn('riscv-none-elf/lib/libc.a', inventory)

            # Linux host executables must not leak into the foreign-host package.
            self.assertFalse((prefix / 'riscv-none-elf/bin/as').exists())
            self.assertFalse((prefix / 'lib/gcc/riscv-none-elf/16.2.0/plugin/host.so').exists())

            # Only host tools should be built; target libraries must be reused.
            make = [call.args for call in commands.call_args_list if call.args[0] == 'make']

            self.assertIn(('make', '-j' + str(os.cpu_count() or 1), 'all-gcc', 'all-lto-plugin'), make)
            self.assertFalse(any('target-' in arg for call in make for arg in call))

            # Verify ARM64 selects LLVM-MinGW and static runtime linking, while patches remain in common preparation.
            if system == 'windows_arm64':
                configure = next(call for call in commands.call_args_list if str(call.args[0]).endswith('/gcc/configure'))

                self.assertIn('--host=aarch64-w64-mingw32', configure.args)
                self.assertEqual(configure.kwargs['env']['CC'], 'aarch64-w64-mingw32-clang')
                self.assertEqual(configure.kwargs['env']['LDFLAGS'], '-static')
                self.assertFalse(any(call.args[:2] == ('git', 'apply') for call in commands.call_args_list))

    def test_host_build_reuses_libraries_without_linux_binaries(self):
        # Exercise the default Windows x64 host against the full target-data reuse contract.
        self.exercise()

    def test_windows_x86_cross_build(self):
        # Apply the same host-only build and target-data preservation checks to 32-bit Windows.
        self.exercise(system='windows_x86')

    def test_windows_arm64_cross_build(self):
        # Apply the reuse checks plus LLVM-MinGW selection checks to Windows ARM64.
        self.exercise(system='windows_arm64')

    def test_mismatched_shared_inputs_fail_before_build(self):
        # Change the current source identity and require rejection of the previously built shared libraries.
        with self.assertRaisesRegex(RuntimeError, 'do not match'):
            self.exercise(changed=True)

    def test_host_install_cannot_overwrite_shared_libraries(self):
        # Require failure when a simulated host installation damages a reused target file.
        with self.assertRaisesRegex(RuntimeError, 'changed shared target data'):
            self.exercise(corrupt_install=True)
