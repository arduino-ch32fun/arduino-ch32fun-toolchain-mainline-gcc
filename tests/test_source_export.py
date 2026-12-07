"""Exercise pinned submodule restoration in original and exported SHA-1 repositories."""

import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

# Copy the repository-owned CI and build helpers into isolated fixtures; no external sync utility is needed.
ROOT = Path(__file__).resolve().parents[1]


class SourceExportTests(unittest.TestCase):

    def test_prepare_restore_and_validate_both_checkouts(self):
        # Keep upstreams, the parent checkout, exported snapshot, and cached archives isolated from real sources.
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source = base / 'source'

            source.mkdir()

            # Supply fixture commit identities and deliberately hostile Git hash defaults to test explicit SHA-1 handling.
            env = {**os.environ, 'GIT_AUTHOR_NAME': 'Test',
                   'GIT_AUTHOR_EMAIL': 'test@example.com',
                   'GIT_COMMITTER_NAME': 'Test',
                   'GIT_COMMITTER_EMAIL': 'test@example.com',
                   'GIT_DEFAULT_HASH': 'sha256'}  # Explicit SHA-1 initialization must override the environment.

            def run(cwd, *args):
                # Run fixture commands with captured diagnostics so a failure identifies the actual failing operation.
                result = subprocess.run(args, cwd=cwd, env=env, text=True, capture_output=True)

                # Stop the test at the first failed fixture or CI command instead of inspecting incomplete output.
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

                return result.stdout.strip()

            # Build the source repository from the files needed by the CI test.
            run(source, 'git', 'init', '-q', '--object-format=sha1')

            # Copy only the real helpers and matrix required for cache restoration and input validation.
            for relative in ('scripts/build.py', 'ci/source-cache.py', 'compiler_matrix.json'):
                target = source / relative

                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / relative, target)

            # Collect exact commit pins and .gitmodules entries while constructing the three upstream fixtures.
            pins = {}
            modules = []

            for component in ('gcc', 'binutils', 'picolibc'):
                # Give each component an independent SHA-1 upstream despite the SHA-256 environment default.
                upstream = base / component

                upstream.mkdir()
                run(upstream, 'git', 'init', '-q', '--object-format=sha1')

                # Create the upstream revision that the source checkout will pin.
                (upstream / 'example').write_text('pinned contents\n')
                run(upstream, 'git', 'add', '.')
                run(upstream, 'git', 'commit', '-qm', 'pinned')

                # Record the fixed revision and its upstream URL.
                pin = run(upstream, 'git', 'rev-parse', 'HEAD')
                relative = f'sources/{component}'
                pins[relative] = pin  # Freeze the commit before advancing the upstream repository.

                modules.append(f'[submodule "{relative}"]\n path = {relative}\n url = {upstream}\n')
                run(source, 'git', 'update-index', '--add', '--cacheinfo', f'160000,{pin},{relative}')

                # Provide an empty patch series so build validation can inspect each component.
                patch_dir = source / 'patches' / component

                patch_dir.mkdir(parents=True)
                (patch_dir / 'series').write_text('')  # This fixture tests pin handling without modifying source code.

                # Advancing upstream must not change the downloaded revision.
                (upstream / 'example').write_text('new upstream contents\n')
                run(upstream, 'git', 'commit', '-qam', 'new upstream')

            # Write the same source URLs and paths that cache preparation will discover in a real checkout.
            (source / '.gitmodules').write_text(''.join(modules))

            # Include private paths in the original checkout so the modeled export can exclude them.
            for relative in ('.gitea/private', 'ci/gitea/private'):
                target = source / relative

                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text('excluded')

            # Stage the fixture files, then restore the gitlinks removed by git add.
            run(source, 'git', 'add', '.')

            for relative, pin in pins.items():
                run(source, 'git', 'update-index', '--add', '--cacheinfo', f'160000,{pin},{relative}')

            # Commit the source pins so native-mode restoration can read them from HEAD.
            run(source, 'git', 'commit', '-qm', 'source fixture')

            # Model the published snapshot using only files shipped in this repo.
            exported = base / 'exported'

            exported.mkdir()

            # Copy public helper trees while excluding the Gitea-only subtree.
            for relative in ('scripts', 'ci', 'patches'):
                shutil.copytree(source / relative, exported / relative, ignore=shutil.ignore_patterns('gitea'))

            # Keep upstream discovery and the compiler matrix available in the standalone snapshot.
            for relative in ('.gitmodules', 'compiler_matrix.json'):
                shutil.copy2(source / relative, exported / relative)

            # Start a fresh SHA-1 snapshot without copying the original repository history.
            run(exported, 'git', 'init', '-q', '--object-format=sha1')
            run(exported, 'git', 'add', '.')

            # Preserve the exact submodule references alongside the public files.
            for relative, pin in pins.items():
                run(exported, 'git', 'update-index', '--add', '--cacheinfo', f'160000,{pin},{relative}')

            run(exported, 'git', 'commit', '-qm', 'exported fixture')

            # Exercise identical cache operations for the original checkout and fresh public snapshot.
            for checkout in (source, exported):

                with self.subTest(checkout=checkout.name):
                    # Fetch the recorded commits into portable archives before making upstream access unavailable.

                    run(checkout, 'python3', 'ci/source-cache.py', 'prepare')

                    # Restore needs only the artifacts, not access to upstream.
                    hidden = []

                    for component in ('gcc', 'binutils', 'picolibc'):

                        upstream = base / component
                        moved = base / (component + '.hidden')

                        upstream.rename(moved)  # Make the upstream unavailable during artifact restoration.
                        hidden.append((upstream, moved))

                    try:
                        run(checkout, 'python3', 'ci/source-cache.py', 'restore')
                    # Restore upstream paths even after failure so cleanup and the next checkout scenario remain reliable.
                    finally:
                        for upstream, moved in hidden:
                            moved.rename(upstream)

                    # Validate the restored checkouts against their recorded pins.
                    spec = importlib.util.spec_from_file_location('export_build', checkout / 'scripts/build.py')
                    build = importlib.util.module_from_spec(spec)

                    spec.loader.exec_module(build)

                    # Validate pins through the copied build helper, using that fixture's own repository root.
                    records = build.inputs()

                    # Require both the recorded revision and file bytes to match the older pin, not the advanced upstream HEAD.
                    for component in build.COMPONENTS:
                        
                        self.assertEqual(records[component]['revision'], pins[f'sources/{component}'])
                        self.assertEqual((checkout / 'sources' / component / 'example').read_text(), 'pinned contents\n')

                        # Preserve each upstream URL even though restoration did
                        # not contact it. Checkout cleanup relies on this setting.
                        origin = subprocess.check_output(['git', 'config', '--local', '--get', 'remote.origin.url'], cwd=checkout / 'sources' / component, text=True).strip()

                        self.assertEqual(origin, str(base / component))

                    # Run the exact submodule query used by actions/checkout's
                    # credential cleanup; missing origin settings abort foreach.
                    run(checkout, 'git', 'submodule', 'foreach', '--recursive', 'git config --local --show-origin --name-only --get-regexp remote.origin.url')

                    # Pin validation must still reject an altered source checkout.
                    gcc = checkout / 'sources/gcc'

                    (gcc / 'example').write_text('modified\n')
                    run(gcc, 'git', 'commit', '-qam', 'unexpected revision')

                    # An unexpected local commit must be rejected in either checkout.
                    with self.assertRaisesRegex(RuntimeError, 'pinned revision'):
                        build.inputs()
