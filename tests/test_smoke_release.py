"""Exercise Windows environment preparation before invoking packaged tools."""

import hashlib
import io
import json
from pathlib import Path
import runpy
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class SmokeReleaseTests(unittest.TestCase):
    """Exercise real archive setup with mocked compiler execution.

    Windows environment casing must be tested even when the suite runs on Linux."""

    def test_windows_uppercase_environment(self):
        # Exercise Windows' uppercase environment keys for the x64 package.
        self.exercise_windows('windows_amd64')

    def test_windows_x86_executable_suffix(self):
        # Require .exe resolution for the 32-bit Windows package too.
        self.exercise_windows('windows_x86')

    def test_windows_arm64_executable_suffix(self):
        # Require .exe resolution for ARM64 without executing a foreign binary on this test host.
        self.exercise_windows('windows_arm64')

    def exercise_windows(self, system):

        # Load smoke() without entering the script's command-line path.
        namespace = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'ci/smoke-release.py'))

        # Retain the real function so archive setup and environment cleanup remain under test.
        smoke = namespace['smoke']

        # Build a minimal release archive and extract it only in temporary storage.
        with tempfile.TemporaryDirectory() as temporary:

            root = Path(temporary)
            archive = root / 'package.tar.gz'

            # An empty matrix isolates setup from the actual compiler/link tests.
            with tarfile.open(archive, 'w:gz') as tar:

                for name, data in {'package.json': {'system': [system]}, 'share/ch32-toolchain/compiler_matrix.json': {'profiles': []},}.items():
                    # Serialize each metadata file with its correct tar member size for real extraction.
                    payload = json.dumps(data).encode()
                    entry = tarfile.TarInfo(name)
                    entry.size = len(payload)

                    tar.addfile(entry, io.BytesIO(payload))

            # Give the archive a matching checksum so this test reaches Windows environment preparation.
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()

            archive.with_name(archive.name + '.sha256').write_text(digest)

            # Include outside compiler/header paths that must be removed before packaged tools run.
            environment = {
                'SYSTEMROOT': 'C:/Windows',
                'PATH': 'C:/build-tools',
                'GCC_EXEC_PREFIX': 'C:/other-compiler',  # Must be removed before invoking the packaged compiler.
                'CPATH': 'C:/other-headers',  # External headers must not make a broken package appear usable.
            }

            # Simulate Windows without changing pathlib's host implementation.
            with (
                patch.dict(smoke.__globals__, os=SimpleNamespace(name='nt', environ=environment)),
                patch('subprocess.check_output', return_value='16.2.0') as command,
            ):
                # Run real checksum, extraction, host-identity, and environment setup with only compiler execution mocked.
                smoke(archive, system, root)

            # The version query must target the packaged Windows executable, not a suffixless or PATH-resolved tool.
            self.assertTrue(command.call_args.args[0][0].endswith('riscv-none-elf-gcc.exe'))

            # Compiler subprocesses must receive a clean Windows environment.
            passed = command.call_args.kwargs['env']

            self.assertEqual(passed['PATH'], str(Path('C:/Windows') / 'System32'))
            self.assertEqual(passed['SYSTEMROOT'], 'C:/Windows')
            self.assertNotIn('GCC_EXEC_PREFIX', passed)
            self.assertNotIn('CPATH', passed)

            # The caller environment must remain unchanged.
            self.assertEqual(environment['PATH'], 'C:/build-tools')
