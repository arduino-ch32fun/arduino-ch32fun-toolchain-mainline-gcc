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

        namespace = runpy.run_path(str(
            Path(__file__).resolve().parents[1] / 'ci/smoke-release.py'
        ))

        smoke = namespace['smoke']

        with tempfile.TemporaryDirectory() as temporary:

            root = Path(temporary)

            archive = root / 'package.tar.gz'

            # An empty matrix isolates setup from the actual compiler/link tests.
            with tarfile.open(archive, 'w:gz') as tar:
                
                for name, data in {
                    'package.json': {'system': ['windows_amd64']},
                    'share/ch32-toolchain/compiler_matrix.json': {'profiles': []},
                }.items():
                    payload = json.dumps(data).encode()
                    entry = tarfile.TarInfo(name)
                    entry.size = len(payload)
                    tar.addfile(entry, io.BytesIO(payload))

            digest = hashlib.sha256(archive.read_bytes()).hexdigest()

            archive.with_name(archive.name + '.sha256').write_text(digest)

            environment = {
                'SYSTEMROOT': 'C:/Windows',
                'PATH': 'C:/build-tools',
                'GCC_EXEC_PREFIX': 'C:/other-compiler',
                'CPATH': 'C:/other-headers',
            }
            
            # Simulate Windows without changing pathlib's host implementation.
            with (
                patch.dict(smoke.__globals__, os=SimpleNamespace(
                    name='nt', environ=environment
                )),
                patch('subprocess.check_output', return_value='16.2.0') as command,
            ):
                smoke(archive, 'windows_amd64', root)

            passed = command.call_args.kwargs['env']
            self.assertEqual(passed['PATH'], str(Path('C:/Windows') / 'System32'))
            self.assertEqual(passed['SYSTEMROOT'], 'C:/Windows')
            self.assertNotIn('GCC_EXEC_PREFIX', passed)
            self.assertNotIn('CPATH', passed)
            self.assertEqual(environment['PATH'], 'C:/build-tools')
