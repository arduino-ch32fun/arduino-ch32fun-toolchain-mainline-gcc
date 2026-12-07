"""Exercise source downloads from both native gitlinks and standalone SHA-1 exports."""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class SourceExportTests(unittest.TestCase):
    def test_prepare_restore_and_validate_both_formats(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source = base / 'source'
            source.mkdir()
            env = {**os.environ, 'GIT_AUTHOR_NAME': 'Test',
                   'GIT_AUTHOR_EMAIL': 'test@example.com',
                   'GIT_COMMITTER_NAME': 'Test',
                   'GIT_COMMITTER_EMAIL': 'test@example.com',
                   'GIT_DEFAULT_HASH': 'sha256'}

            def run(cwd, *args):
                result = subprocess.run(args, cwd=cwd, env=env, text=True,
                                        capture_output=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return result.stdout.strip()

            run(source, 'git', 'init', '-q', '--object-format=sha1')
            for relative in ('scripts/sync-github.sh', 'scripts/build.py',
                             'ci/source-cache.py', 'compiler_matrix.json'):
                target = source / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / relative, target)
            pins = {}
            modules = []
            for component in ('gcc', 'binutils', 'picolibc'):
                upstream = base / component
                upstream.mkdir()
                run(upstream, 'git', 'init', '-q', '--object-format=sha1')
                (upstream / 'example').write_text('pinned contents\n')
                run(upstream, 'git', 'add', '.')
                run(upstream, 'git', 'commit', '-qm', 'pinned')
                pin = run(upstream, 'git', 'rev-parse', 'HEAD')
                relative = f'sources/{component}'
                pins[relative] = pin
                modules.append(f'[submodule "{relative}"]\n path = {relative}\n url = {upstream}\n')
                run(source, 'git', 'update-index', '--add', '--cacheinfo',
                    f'160000,{pin},{relative}')
                patch_dir = source / 'patches' / component
                patch_dir.mkdir(parents=True)
                (patch_dir / 'series').write_text('')
                # Advancing upstream must not change the downloaded revision.
                (upstream / 'example').write_text('new upstream contents\n')
                run(upstream, 'git', 'commit', '-qam', 'new upstream')
            (source / '.gitmodules').write_text(''.join(modules))
            for relative in ('.gitea/private', 'ci/gitea/private'):
                target = source / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text('excluded')
            run(source, 'git', 'add', '.')
            for relative, pin in pins.items():
                run(source, 'git', 'update-index', '--add', '--cacheinfo',
                    f'160000,{pin},{relative}')
            run(source, 'git', 'commit', '-qm', 'source fixture')
            remote = base / 'github.git'
            run(base, 'git', 'init', '--bare', '-q', '--object-format=sha1', str(remote))
            run(source, 'bash', 'scripts/sync-github.sh', '--dry-run', str(remote))
            self.assertEqual(run(base, 'git', '--git-dir=' + str(remote), 'for-each-ref'), '')
            run(source, 'bash', 'scripts/sync-github.sh', str(remote))
            self.assertIn('Already synced', run(source, 'bash', 'scripts/sync-github.sh', str(remote)))
            exported = base / 'exported'
            run(base, 'git', 'clone', '-q', '-b', 'main', str(remote), str(exported))
            self.assertEqual(json.loads((exported / 'source-pins.json').read_text()), pins)
            self.assertFalse((exported / '.gitea').exists())
            self.assertFalse((exported / 'ci/gitea').exists())
            self.assertFalse((exported / 'sources').exists())

            for checkout in (source, exported):
                with self.subTest(checkout=checkout.name):
                    run(checkout, 'python3', 'ci/source-cache.py', 'prepare')
                    # Restore needs only the artifacts, not access to upstream.
                    hidden = []
                    for component in ('gcc', 'binutils', 'picolibc'):
                        upstream = base / component
                        moved = base / (component + '.hidden')
                        upstream.rename(moved)
                        hidden.append((upstream, moved))
                    try:
                        run(checkout, 'python3', 'ci/source-cache.py', 'restore')
                    finally:
                        for upstream, moved in hidden:
                            moved.rename(upstream)
                    spec = importlib.util.spec_from_file_location('export_build', checkout / 'scripts/build.py')
                    build = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(build)
                    records = build.inputs()
                    for component in build.COMPONENTS:
                        self.assertEqual(records[component]['revision'], pins[f'sources/{component}'])
                        self.assertEqual((checkout / 'sources' / component / 'example').read_text(), 'pinned contents\n')
                    # Pin validation must still reject an altered source checkout.
                    gcc = checkout / 'sources/gcc'
                    (gcc / 'example').write_text('modified\n')
                    run(gcc, 'git', 'commit', '-qam', 'unexpected revision')
                    with self.assertRaisesRegex(RuntimeError, 'pinned revision'):
                        build.inputs()
