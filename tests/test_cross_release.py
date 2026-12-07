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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import build as builder


class CrossReleaseTests(unittest.TestCase):
    """Model host installation separately from target data to catch accidental rebuilds
    and overwrites without needing foreign-host compilers."""

    def exercise(self, *, changed=False, corrupt_install=False):

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            shared = root / 'shared'
            shared.mkdir()
            base = {
                'sources': {}, 'compiler_matrix': builder.COMPILER_MATRIX,
                'multilib': builder.MULTILIB,
                'libc_options': builder.picolibc_options('single'),
                'libstdcxx_options': builder.LIBSTDCXX_OPTIONS,
                'picolibc_cflags': builder.PICOLIBC_CFLAGS,
            }

            (shared / 'manifest.json').write_text(json.dumps(base))

            profiles = {
                'profiles': {'multi': builder.picolibc_options('multi')},
                'base_manifest_sha256': hashlib.sha256(
                    (shared / 'manifest.json').read_bytes()).hexdigest(),
            }

            (shared / 'profiles-manifest.json').write_text(json.dumps(profiles))

            files = {
                'riscv-none-elf/lib/libc.a': b'libc',
                'riscv-none-elf/lib/ldscripts/elf32briscv.x': b'producer search paths',
                'riscv-none-elf/picolibc/multi/lib/libstdc++.a': b'multi-cxx',
                'lib/gcc/riscv-none-elf/16.2.0/libgcc.a': b'libgcc',
                'riscv-none-elf/bin/as': b'Linux executable',
                'lib/gcc/riscv-none-elf/16.2.0/plugin/host.so': b'Linux plugin',
            }

            for name, data in files.items():
                path = shared / 'install' / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)

            def prepare(build, manifest):
                build.mkdir(parents=True)
                (build / 'manifest.json').write_text(json.dumps(manifest))

            def command(*args, **kwargs):

                if 'install' in args and kwargs['cwd'].name == 'binutils':

                    script = root / 'build/cross-windows_amd64/install/riscv-none-elf/lib/ldscripts/elf32briscv.x'
                    self.assertFalse(script.exists())
                    script.parent.mkdir(parents=True)
                    script.write_bytes(b'host search paths')

                if corrupt_install and 'install-gcc' in args:

                    path = root / 'build/cross-windows_amd64/install/riscv-none-elf/lib/libc.a'
                    path.write_bytes(b'overwritten')


            with (
                patch.object(sys, 'platform', 'linux'),
                patch.object(builder, 'ROOT', root),
                patch.object(builder, 'inputs', return_value={'changed': True} if changed else {}),
                patch.object(builder, 'prepare', side_effect=prepare),
                patch.object(builder, 'run', side_effect=command) as commands,
                patch.object(builder, 'output', return_value='16.2.0'),
                patch.object(sys, 'argv', ['cross-release.py', '--system', 'windows_amd64', '--shared', str(shared)]),
            ):

                runpy.run_path(str(ROOT / 'ci/cross-release.py'), run_name='__main__')

            prefix = root / 'build/cross-windows_amd64/install'

            self.assertEqual((prefix / 'riscv-none-elf/lib/libc.a').read_bytes(), b'libc')

            self.assertEqual(
                (prefix / 'riscv-none-elf/lib/ldscripts/elf32briscv.x').read_bytes(),
                b'host search paths',
            )

            inventory = json.loads((prefix.parent / 'reused-profile-files.json').read_text())

            self.assertNotIn('riscv-none-elf/lib/ldscripts/elf32briscv.x', inventory)

            self.assertIn('riscv-none-elf/lib/libc.a', inventory)

            self.assertFalse((prefix / 'riscv-none-elf/bin/as').exists())

            self.assertFalse((prefix / 'lib/gcc/riscv-none-elf/16.2.0/plugin/host.so').exists())

            make = [call.args for call in commands.call_args_list if call.args[0] == 'make']

            self.assertIn(('make', '-j' + str(os.cpu_count() or 1), 'all-gcc', 'all-lto-plugin'), make)
            
            self.assertFalse(any('target-' in arg for call in make for arg in call))

    def test_host_build_reuses_libraries_without_linux_binaries(self):
        self.exercise()

    def test_mismatched_shared_inputs_fail_before_build(self):
        with self.assertRaisesRegex(RuntimeError, 'do not match'):
            self.exercise(changed=True)

    def test_host_install_cannot_overwrite_shared_libraries(self):
        with self.assertRaisesRegex(RuntimeError, 'changed shared target data'):
            self.exercise(corrupt_install=True)
