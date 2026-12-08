"""Check release dependency gates and complete-platform publication inputs."""

import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

# Locate production release helpers while keeping all generated fixtures in temporary directories.
ROOT = Path(__file__).resolve().parents[1]

# Share the real host-platform definitions with dependency-policy tests.
sys.path.insert(0, str(ROOT / "scripts"))
import host_platform

# Load the hyphenated publication script as an importable module without running its CLI.
spec = importlib.util.spec_from_file_location("publish_release", ROOT / "ci/publish-release.py")

# Create the module object so its API helpers can be invoked and mocked directly.
publish_release = importlib.util.module_from_spec(spec)

# Initialize production release validation and publication functions for the tests.
spec.loader.exec_module(publish_release)


class DependencyTests(unittest.TestCase):
    """Feed synthetic executable headers and dependency reports to the validator.

    This checks policy on any host, not whether real binaries can execute."""

    def check_binary(self, header, system, report):
        # Place a synthetic binary in a realistic installation layout without requiring a foreign compiler.
        with tempfile.TemporaryDirectory() as temporary:

            # Create only the bin directory needed for the validator's executable scan.
            root = Path(temporary)

            (root / "bin").mkdir()
            path = root / "bin/compiler"

            # Supply the format/architecture header while mocking the external dependency-inspection report.
            path.write_bytes(header)

            # Run the real validation policy using controlled tool output, independent of this machine's OS.
            with patch.object(host_platform.subprocess, "check_output", return_value=report):
                return host_platform.verify(root, system)

    def test_arm64_elf_requires_static_dependencies(self):

        # Construct a little-endian ELF64 header identifying an AArch64 host executable.
        header = bytearray(64)
        header[:6] = b"\x7fELF\x02\x01"
        header[18:20] = (183).to_bytes(2, "little")

        # Accept an ARM64 Linux binary with no dynamic loader or shared-library dependencies.
        self.assertTrue(self.check_binary(header, "linux_aarch64", "no dynamic section"))

        # Reject the same architecture when it needs a host dynamic loader.
        with self.assertRaisesRegex(RuntimeError, "Dynamic host dependency"):
            self.check_binary(header, "linux_aarch64", "INTERP /lib/ld-linux-aarch64.so.1")

        # Reject an ARM64 executable mislabeled as a Linux x64 package.
        with self.assertRaisesRegex(RuntimeError, "Wrong host"):
            self.check_binary(header, "linux_x86_64", "")

    def test_windows_rejects_msys_and_gcc_runtime_dlls(self):

        # Select PE validation with a minimal DOS signature; architecture comes from the mocked inspector report.
        header = b"MZ" + bytes(62)

        # Model a Windows x64 executable importing only Windows-provided runtime DLLs.
        report = (
            "file format pei-x86-64\nDLL Name: KERNEL32.dll\nDLL Name: ucrtbase.dll"
        )

        # Accept the allowed system dependencies before introducing one forbidden dependency at a time.
        self.assertTrue(self.check_binary(header, "windows_amd64", report))

        # Reject MSYS, GCC, and pthread runtime DLLs that would require an external compiler installation.
        for dll in ("msys-2.0.dll", "libgcc_s_seh-1.dll", "libwinpthread-1.dll"):

            with (
                self.subTest(dll=dll),
                self.assertRaisesRegex(RuntimeError, "Non-system Windows"),
            ):

                self.check_binary(header, "windows_amd64", report + "\nDLL Name: " + dll)

    def test_windows_x86_architecture_and_dependencies(self):
        # Model a 32-bit Windows executable with only Windows system imports.
        header = b"MZ" + bytes(62)
        report = "file format pei-i386\nDLL Name: KERNEL32.dll\nDLL Name: msvcrt.dll"

        # Accept the matching x86 package identity and permitted DLLs.
        self.assertTrue(self.check_binary(header, "windows_x86", report))

        # Reject a 32-bit executable inside an advertised Windows x64 package.
        with self.assertRaisesRegex(RuntimeError, "Wrong Windows architecture"):
            self.check_binary(header, "windows_amd64", report)

        # Reject a dynamically required GCC runtime even when the executable architecture is correct.
        with self.assertRaisesRegex(RuntimeError, "Non-system Windows"):
            self.check_binary(header, "windows_x86", report + "\nDLL Name: libgcc_s_dw2-1.dll")

        # Simulate native i686 Windows detection independently of the host running this test.
        with (
            patch.object(host_platform.platform, "system", return_value="Windows"),
            patch.object(host_platform.platform, "machine", return_value="i686"),
        ):
            # Map the detected CPU alias to PlatformIO's windows_x86 identifier.
            self.assertEqual(host_platform.native_system(), "windows_x86")

    def test_windows_arm64_architecture_and_dependencies(self):
        # Model LLVM's ARM64 PE format name with only permitted Windows runtime imports.
        header = b"MZ" + bytes(62)
        report = "file format coff-arm64\nDLL Name: KERNEL32.dll\nDLL Name: ucrtbase.dll"  # Only Windows system DLLs are allowed.

        # Accept the correctly identified ARM64 Windows executable.
        self.assertTrue(self.check_binary(header, "windows_arm64", report))

        # Reject an ARM64 binary mislabeled as x64.
        with self.assertRaisesRegex(RuntimeError, "Wrong Windows architecture"):
            self.check_binary(header, "windows_amd64", report)

        # Also reject an x64 binary mislabeled as ARM64.
        with self.assertRaisesRegex(RuntimeError, "Wrong Windows architecture"):
            self.check_binary(header, "windows_arm64", report.replace('coff-arm64', 'pei-x86-64'))

        # Require libc++ to be linked into the tool instead of depending on an external runtime DLL.
        with self.assertRaisesRegex(RuntimeError, "Non-system Windows"):
            self.check_binary(header, "windows_arm64", report + "\nDLL Name: libc++.dll")

        # Simulate native ARM64 Windows detection without executing a Windows program.
        with (
            patch.object(host_platform.platform, "system", return_value="Windows"),
            patch.object(host_platform.platform, "machine", return_value="ARM64"),
        ):
            # Normalize Windows' uppercase CPU name to the package identifier.
            self.assertEqual(host_platform.native_system(), "windows_arm64")

    def test_macos_rejects_homebrew_dylibs(self):

        # Construct a little-endian ARM64 Mach-O header to select macOS validation.
        header = b"\xcf\xfa\xed\xfe" + (0x100000C).to_bytes(4, "little") + bytes(56)

        # Permit Apple's system library, which is part of the supported macOS runtime environment.
        self.assertTrue(self.check_binary(header, "darwin_arm64", "compiler:\n /usr/lib/libSystem.B.dylib (compatibility version 1)",))

        # Reject Homebrew libraries that may exist on a builder but not on a package user's machine.
        with self.assertRaisesRegex(RuntimeError, "Non-system macOS"):

            self.check_binary(header, "darwin_arm64", "compiler:\n /opt/homebrew/lib/libgmp.dylib (compatibility version 1)")

    def test_msys_identifies_native_windows(self):

        # Model an MSYS shell on x64 Windows; shell identity must not become the package host name.
        with (
            patch.object(host_platform.platform, "system", return_value="MSYS_NT-10.0"),
            patch.object(host_platform.platform, "machine", return_value="x86_64"),
        ):
            # Require the native Windows package identifier despite the MSYS platform string.
            self.assertEqual(host_platform.native_system(), "windows_amd64")


class ReleaseTests(unittest.TestCase):

    def test_all_platforms_and_checksums_required(self):

        # Build minimal package metadata archives for validating publication inputs without compiler binaries.
        with tempfile.TemporaryDirectory() as temporary:

            # Keep all synthetic release assets under one disposable download directory.
            root = Path(temporary)

            # Create one correctly named and identified archive for every supported platform.
            for system in host_platform.SYSTEMS:

                # Match real release naming and embedded version/system metadata.
                name = f"toolchain-riscv-16.2.0-picolibc-static-{system}.tar.gz"
                archive = root / name
                package = json.dumps({"version": "16.2.0", "system": [system]}).encode()

                # Store package.json in a real gzip tar so validation exercises archive reading.
                with tarfile.open(archive, "w:gz") as tar:

                    # Set the exact tar member size before writing the JSON payload.
                    info = tarfile.TarInfo("package.json")
                    info.size = len(package)

                    tar.addfile(info, io.BytesIO(package))

                # Provide a sidecar hashing the actual compressed bytes, matching the publication contract.
                checksum = archive.with_name(name + ".sha256")

                checksum.write_text(f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {name}\n")

            # Require the complete archive/checksum pair count for the default platform set.
            self.assertEqual(len(publish_release.release_files(root, "v16.2.0")), 2 * len(host_platform.SYSTEMS))
            # Corrupt one sidecar while leaving its archive intact to isolate checksum rejection.
            checksum.write_text("invalid checksum")

            # A wrong checksum must reject the entire release set.
            with self.assertRaisesRegex(RuntimeError, "Invalid checksum"):
                publish_release.release_files(root, "v16.2.0")

            # Remove the last platform archive to exercise missing-artifact detection.
            archive.unlink()

            # The default platform set must fail when any required archive is missing.
            with self.assertRaisesRegex(RuntimeError, "Expected exactly one"):
                publish_release.release_files(root, "v16.2.0")

            # An explicitly selected platform set may omit ARM64 macOS; the default still requires it.
            gitea_systems = tuple(system for system in host_platform.SYSTEMS if system != "darwin_arm64")

            # An explicitly selected subset may succeed when only an excluded platform is missing.
            self.assertEqual(len(publish_release.release_files(root, "v16.2.0", gitea_systems)), 2 * len(gitea_systems))

            # Remove an archive that is required even by the selected subset.
            (root / "toolchain-riscv-16.2.0-picolibc-static-linux_aarch64.tar.gz").unlink()

            # Subset selection must still enforce completeness for every selected host.
            with self.assertRaisesRegex(RuntimeError, "Expected exactly one"):
                publish_release.release_files(root, "v16.2.0", gitea_systems)

            # Reject invalid version/tag text before using it to locate release assets.
            with self.assertRaises(ValueError):
                publish_release.release_files(root, "../invalid")


class ReleaseNotesTests(unittest.TestCase):
    def setUp(self):
        # Use real temporary Git history so tag ancestry and annotated tags are exercised.
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

        self.addCleanup(self.temporary.cleanup)
        self.git("init", "-q", "--object-format=sha1", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("commit", "--allow-empty", "-qm", "Initial toolchain")

    def git(self, *args):
        # Capture fixture output and propagate failed Git commands instead of masking setup failures.
        return subprocess.check_output(["git", *args], cwd=self.root, text=True, stderr=subprocess.PIPE).strip()

    def test_release_ranges_follow_built_history(self):
        # The first tagged release includes its initial history, excluding its own tag as a baseline.
        self.git("tag", "-a", "v1.0.0", "-m", "First release")
        first = self.git("rev-parse", "HEAD")
        notes = publish_release.release_notes(self.root, "v1.0.0", "v1.0.0")

        self.assertIn("Changes in the first release", notes)
        self.assertIn("Initial toolchain", notes)

        # A higher version on a separate branch must not become the comparison baseline.
        self.git("checkout", "-qb", "other")
        self.git("commit", "--allow-empty", "-qm", "Unrelated branch change")
        self.git("tag", "v99.0.0")
        self.git("checkout", "-q", "main")
        self.git("commit", "--allow-empty", "-qm", "Fix allocator locking")
        self.git("tag", "development-marker")
        self.git("commit", "--allow-empty", "-qm", "Fix stdio locks")
        self.git("tag", "-a", "v1.1.0", "-m", "Second release")
        built = self.git("rev-parse", "HEAD")

        # Later checkout changes must not leak into notes for the already-built tag.
        self.git("commit", "--allow-empty", "-qm", "Future change")
        notes = publish_release.release_notes(self.root, "v1.1.0", "v1.1.0")

        self.assertIn("Changes since v1.0.0", notes)
        self.assertLess(notes.index("Fix allocator locking"), notes.index("Fix stdio locks"))
        self.assertNotIn("Initial toolchain", notes)
        self.assertNotIn("Unrelated branch change", notes)
        self.assertNotIn("Future change", notes)

        # Date-tag releases use the exact built commit before the new tag has been created.
        notes = publish_release.release_notes(self.root, built)

        self.assertIn("Changes since v1.1.0", notes)
        self.assertIn("No new commits", notes)

        # A newer reachable date tag also serves as the next release's baseline.
        self.git("tag", "2026-12-06-1")
        self.git("commit", "--allow-empty", "-qm", "Add another fix")
        notes = publish_release.release_notes(self.root, "HEAD")

        self.assertIn("Changes since 2026-12-06-1", notes)
        self.assertIn("Add another fix", notes)
        self.assertNotIn("Future change", notes)

        # A shallow boundary must fail explicitly instead of silently omitting earlier changes.
        (self.root / ".git/shallow").write_text(first + "\n")

        with self.assertRaisesRegex(RuntimeError, "full Git history"):
            publish_release.release_notes(self.root, "HEAD")


class DateReleaseTests(unittest.TestCase):
    """Exercise tag allocation against simulated Gitea API responses."""

    def test_existing_github_date_tag_is_not_a_prerelease(self):
        # Existing GitHub date tags must publish normally despite containing hyphens.
        for tag, expected in (("2026-12-07", False), ("2026-12-07-1", False), ("v16.2.0-rc1", True)):

            responses = [publish_release.urllib.error.HTTPError('https://example.test', 404, '', {}, None), io.BytesIO(b'{"id": 7}'), io.BytesIO(b'{}')]

            # Simulate release creation without contacting GitHub or creating a tag.
            with patch.dict(publish_release.os.environ, {"RELEASE_TOKEN": "test"}), patch.object(publish_release.urllib.request, "urlopen", side_effect=responses) as api:
                publish_release.publish("github", "https://example.test", "owner/repo", tag, [])

            # Check the actual draft request rather than just the tag classification.
            draft = next(json.loads(call.args[0].data) for call in api.call_args_list if call.args[0].method == "POST")

            self.assertEqual(draft["tag_name"], tag)
            self.assertEqual(draft["prerelease"], expected)

    def test_date_tag_and_collisions(self):
        # Cover a free date tag and a date already occupied by another release or tag.
        for occupied in (False, True):
            with self.subTest(occupied=occupied):
                # Include an unpublished tag and a concurrent creator that wins
                # the POST race. Both must advance the suffix without overwrites.
                responses = []

                # Model an existing date tag, then a concurrent creator winning the first suffixed candidate.
                if occupied:
                    responses.extend([io.BytesIO(b'{}'), publish_release.urllib.error.HTTPError('https://example.test', 404, '', {}, None), publish_release.urllib.error.HTTPError('https://example.test', 409, '', {}, None), io.BytesIO(b'{}'),])

                # Finish with a free candidate, successful reservation, absent release, draft creation, and publication.
                responses.extend([publish_release.urllib.error.HTTPError('https://example.test', 404, '', {}, None), io.BytesIO(b'{}'), publish_release.urllib.error.HTTPError('https://example.test', 404, '', {}, None), io.BytesIO(b'{"id": 7}'), io.BytesIO(b'{}'),])

                # Freeze the date and simulate API replies so no network calls or real tags are created.
                with patch.dict(publish_release.os.environ, {"RELEASE_TOKEN": "test"}), \
                        patch.object(publish_release, "datetime") as clock, \
                        patch.object(publish_release.urllib.request, "urlopen", side_effect=responses) as api:
                    # Choose a fixed UTC date to make suffix expectations deterministic.
                    clock.now.return_value.strftime.return_value = "2026-11-23"

                    # Exercise actual date-tag selection and draft publication with the controlled API sequence.
                    publish_release.publish("gitea", "https://example.test/gitea", "owner/repo", None, [], date_tag=True, target="a" * 40, notes="## Changes since v1.0.0\n\n- Fix allocator locking (abc1234)")
                    # Date tags must use UTC consistently across runners in different local time zones.
                    clock.now.assert_called_once_with(publish_release.timezone.utc)

                # Recover outgoing requests and determine the expected final candidate after any collisions.
                calls = [call.args[0] for call in api.call_args_list]
                tag = "2026-11-23-2" if occupied else "2026-11-23"
                created = [json.loads(req.data) for req in calls
                           if req.method == "POST" and req.full_url.endswith("/tags")]

                # The successful reservation must point to the exact built commit with the expected unused tag.
                self.assertEqual(created[-1], {"tag_name": tag, "target": "a" * 40})

                # Check that publication starts as a draft with the selected tag.
                draft = next(json.loads(req.data) for req in calls if req.method == "POST" and req.full_url.endswith("/releases"))

                # Require the selected tag, initial draft visibility, and non-prerelease status for date releases.
                self.assertEqual(draft["tag_name"], tag)
                self.assertIn("## Changes since v1.0.0\n\n- Fix allocator locking (abc1234)", draft["body"])
                self.assertTrue(draft["draft"])
                self.assertFalse(draft["prerelease"])
                # The final API change must publish the completed draft.
                self.assertEqual(json.loads(calls[-1].data), {"draft": False})

    def test_tag_permission_error_is_not_retried(self):
        # Simulate a permissions failure, which is not a tag-name collision.
        error = publish_release.urllib.error.HTTPError('https://example.test', 403, '', {}, None)

        # Supply fixture credentials and make every attempted API request fail with the same 403.
        with patch.dict(publish_release.os.environ, {"RELEASE_TOKEN": "test"}), \
                patch.object(publish_release.urllib.request, "urlopen", side_effect=error) as api:
            # Propagate the permission failure instead of trying another tag name.
            with self.assertRaises(publish_release.urllib.error.HTTPError):
                publish_release.publish("gitea", "https://example.test", "owner/repo", None, [], date_tag=True, target="a" * 40)

            # Require exactly one request so permissions failures cannot trigger a retry loop.
            self.assertEqual(api.call_count, 1)


class PublicationTests(unittest.TestCase):
    """Check credentials, multipart assets and the final draft visibility change."""

    def test_empty_token_never_contacts_api(self):
        # Treat both an empty value and whitespace-only credentials as missing.
        for token in ("", "  "):
            with self.subTest(token=token), \
                    patch.dict(publish_release.os.environ, {"RELEASE_TOKEN": token}), \
                    patch.object(publish_release.urllib.request, "urlopen") as api:
                # Require a clear local credentials error before any API operation.
                with self.assertRaisesRegex(ValueError, "RELEASE_TOKEN is empty"):
                    publish_release.publish("gitea", "https://example.test/gitea", "owner/repo", None, [], date_tag=True, target="a" * 40)

                # Verify missing credentials never reach the network boundary.
                api.assert_not_called()

    def test_auth_check_is_read_only_and_rejects_invalid_token(self):
        # Cover both accepted credentials and an API rejection of the supplied token.
        for unauthorized in (False, True):
            # Return repository metadata for success or a 401 error for the invalid-token case.
            response = (publish_release.urllib.error.HTTPError('https://example.test', 401, '', {}, None)
                        if unauthorized else io.BytesIO(b'{"id": 1}'))

            # Isolate the environment and request spy for each authentication outcome.
            with self.subTest(unauthorized=unauthorized), \
                    patch.dict(publish_release.os.environ, {"RELEASE_TOKEN": "test-job-token"}), \
                    patch.object(publish_release.urllib.request, "urlopen", side_effect=[response]) as api:
                # The read-only probe must propagate a rejected token instead of reporting success.
                if unauthorized:
                    with self.assertRaises(publish_release.urllib.error.HTTPError):
                        publish_release.publish("gitea", "https://example.test/gitea", "owner/repo", None, [], check_auth=True)
                else:
                    publish_release.publish("gitea", "https://example.test/gitea", "owner/repo", None, [], check_auth=True)

                # Inspect the outgoing authentication probe regardless of whether the server accepted it.
                request = api.call_args.args[0]

                # Require one authenticated repository GET, with no tag, release, or asset mutation.
                self.assertEqual(request.method, "GET")
                self.assertEqual(request.full_url, "https://example.test/gitea/api/v1/repos/owner/repo")
                self.assertEqual(request.get_header("Authorization"), "token test-job-token")
                self.assertEqual(api.call_count, 1)

    def test_all_assets_upload_before_publication(self):
        # Use an independent MIME parser to inspect Gitea attachment bodies rather than duplicating their encoding.
        from email.parser import BytesParser
        from email.policy import default

        # Create a complete miniature release set for the upload sequencing test.
        with tempfile.TemporaryDirectory() as temporary:
            # Keep the synthetic archives and sidecars together in disposable storage.
            root = Path(temporary)

            # Prepare correctly identified package metadata for every supported host.
            for system in host_platform.SYSTEMS:
                # Use production asset naming and embedded identity so release_files performs real validation.
                archive = root / f"toolchain-riscv-16.2.0-picolibc-static-{system}.tar.gz"
                package = json.dumps({"version": "16.2.0", "system": [system]}).encode()

                # Write an actual gzip tar containing the package metadata.
                with tarfile.open(archive, "w:gz") as tar:
                    # Give the tar entry the exact JSON payload size before adding its bytes.
                    info = tarfile.TarInfo("package.json")
                    info.size = len(package)

                    tar.addfile(info, io.BytesIO(package))

                # Generate a matching compressed-byte checksum sidecar for each package.
                archive.with_name(archive.name + ".sha256").write_text(f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n")

            # Run production local validation before testing upload behavior.
            files = publish_release.release_files(root, "16.2.0")

            # Require both archive and checksum for every host before constructing API responses.
            self.assertEqual(len(files), 2 * len(host_platform.SYSTEMS))

            # Failure halfway through must leave the draft unpublished. Success
            # must send all original files before the single visibility PATCH.
            for fail_upload in (False, True):
                # Model date-tag lookup/reservation followed by absent-release lookup and draft creation.
                responses = [
                    publish_release.urllib.error.HTTPError('https://example.test', 404, '', {}, None),
                    io.BytesIO(b'{}'),
                    publish_release.urllib.error.HTTPError('https://example.test', 404, '', {}, None),
                    io.BytesIO(b'{"id": 42}'),
                ]
                # Let either every asset upload succeed or only the first four succeed before a server error.
                responses += [io.BytesIO(b'{"id": 1}') for _ in range(4 if fail_upload else len(files))]
                # End with a failed upload or the successful final visibility update.
                responses += ([publish_release.urllib.error.HTTPError('https://example.test', 500, '', {}, None)]
                              if fail_upload else [io.BytesIO(b'{}')])

                # Run publication against the simulated API with disposable credentials.
                with self.subTest(fail_upload=fail_upload), \
                        patch.dict(publish_release.os.environ, {"RELEASE_TOKEN": "test-job-token"}), \
                        patch.object(publish_release.urllib.request, "urlopen", side_effect=responses) as api:
                    # A failed asset upload must propagate its error and stop before publishing the draft.
                    if fail_upload:
                        with self.assertRaises(publish_release.urllib.error.HTTPError):
                            publish_release.publish("gitea", "https://example.test/gitea", "owner/repo", None, files, date_tag=True, target="b" * 40)
                    else:
                        publish_release.publish("gitea", "https://example.test/gitea", "owner/repo", None, files, date_tag=True, target="b" * 40)

                # Collect actual outgoing requests and isolate asset uploads for payload checks.
                requests = [call.args[0] for call in api.call_args_list]
                uploads = [req for req in requests if "/assets?" in req.full_url]

                # Count the failed fifth attempt too; success must attempt every validated asset.
                self.assertEqual(len(uploads), 5 if fail_upload else len(files))

                # Compare each attempted upload with its corresponding original release file.
                for req, path in zip(uploads, files):
                    # Require authenticated POST requests for asset attachment uploads.
                    self.assertEqual(req.method, "POST")
                    self.assertEqual(req.get_header("Authorization"), "token test-job-token")

                    # Inspect the multipart payload separately from the request headers.
                    message = BytesParser(policy=default).parsebytes(("Content-Type: " + req.get_header("Content-type") + "\r\n\r\n").encode() + req.data)
                    parts = list(message.iter_parts())

                    # Require one correctly named attachment carrying the exact original filename and bytes.
                    self.assertEqual(len(parts), 1)
                    self.assertEqual(parts[0].get_param("name", header="content-disposition"), "attachment")
                    self.assertEqual(parts[0].get_filename(), path.name)
                    self.assertEqual(parts[0].get_payload(decode=True), path.read_bytes())

                # Collect visibility-changing requests separately from asset uploads.
                patches = [req for req in requests if req.method == "PATCH"]

                # Failure must leave the draft unpublished; success must publish exactly once.
                self.assertEqual(len(patches), 0 if fail_upload else 1)

                # On success, the sole visibility update must be the final request and set draft to false.
                if not fail_upload:
                    self.assertIs(patches[0], requests[-1])
                    self.assertEqual(json.loads(patches[0].data), {"draft": False})


# Support running this test file directly as well as through discovery.
if __name__ == "__main__":
    unittest.main()
