"""Exercise dependency selection without changing the local machine's packages."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class GithubDependenciesTests(unittest.TestCase):
    def test_only_missing_tools_are_installed(self):
        """A complete runner needs no APT; absent tools request only their packages."""

        for absent in ((), ('gawk', 'makeinfo')):
            with self.subTest(absent=absent), tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary)
                log = directory / 'apt.log'

                # Isolate PATH from the host. Stub commands represent the runner
                # image inventory; sudo records APT arguments instead of executing.
                for name in (
                    'gcc', 'g++', 'make', 'git', 'python3', 'gawk', 'bison',
                    'flex', 'makeinfo', 'curl', 'wget', 'xz', 'pigz',
                    'nproc', 'free', 'df',
                    'file', 'readelf', 'objdump', 'ar', 'ranlib', 'nm',
                    'strip', 'tar', 'perl', 'pkg-config',
                ):
                    if name not in absent:
                        path = directory / name
                        path.write_text('#!/bin/sh\nexit 0\n')
                        path.chmod(0o755)
                (directory / 'sort').symlink_to('/usr/bin/sort')
                sudo = directory / 'sudo'
                sudo.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$APT_LOG"\n')
                sudo.chmod(0o755)

                subprocess.run(
                    ['/bin/bash', str(ROOT / 'ci/github/install-dependencies.sh')],
                    env={**os.environ, 'PATH': str(directory), 'APT_LOG': str(log)},
                    check=True, capture_output=True, text=True,
                )

                if absent:
                    self.assertEqual(log.read_text().splitlines(), [
                        'apt-get update',
                        'apt-get install -y --no-install-recommends gawk texinfo',
                    ])
                else:
                    self.assertFalse(log.exists())
