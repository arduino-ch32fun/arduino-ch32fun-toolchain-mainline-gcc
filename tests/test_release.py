"""Check release dependency gates and complete-platform publication inputs."""

import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

sys.path.insert(0, str(ROOT / "scripts"))
import host_platform

spec = importlib.util.spec_from_file_location(
    "publish_release", ROOT / "ci/publish-release.py"
)

publish_release = importlib.util.module_from_spec(spec)

spec.loader.exec_module(publish_release)


class DependencyTests(unittest.TestCase):
    """Feed synthetic executable headers and dependency reports to the validator.

    This checks policy on any host, not whether real binaries can execute."""

    def check_binary(self, header, system, report):
        with tempfile.TemporaryDirectory() as temporary:

            root = Path(temporary)

            (root / "bin").mkdir()

            path = root / "bin/compiler"

            path.write_bytes(header)

            with patch.object(
                host_platform.subprocess, "check_output", return_value=report
            ):
                return host_platform.verify(root, system)

    def test_arm64_elf_requires_static_dependencies(self):

        header = bytearray(64)

        header[:6] = b"\x7fELF\x02\x01"
        header[18:20] = (183).to_bytes(2, "little")

        self.assertTrue(
            self.check_binary(header, "linux_aarch64", "no dynamic section")
        )

        with self.assertRaisesRegex(RuntimeError, "Dynamic host dependency"):
            self.check_binary(
                header, "linux_aarch64", "INTERP /lib/ld-linux-aarch64.so.1"
            )

        with self.assertRaisesRegex(RuntimeError, "Wrong host"):
            self.check_binary(header, "linux_x86_64", "")

    def test_windows_rejects_msys_and_gcc_runtime_dlls(self):

        header = b"MZ" + bytes(62)

        report = (
            "file format pei-x86-64\nDLL Name: KERNEL32.dll\nDLL Name: ucrtbase.dll"
        )

        self.assertTrue(self.check_binary(header, "windows_amd64", report))

        for dll in ("msys-2.0.dll", "libgcc_s_seh-1.dll", "libwinpthread-1.dll"):

            with (
                self.subTest(dll=dll),
                self.assertRaisesRegex(RuntimeError, "Non-system Windows"),
            ):

                self.check_binary(
                    header, "windows_amd64", report + "\nDLL Name: " + dll
                )

    def test_macos_rejects_homebrew_dylibs(self):

        header = b"\xcf\xfa\xed\xfe" + (0x100000C).to_bytes(4, "little") + bytes(56)

        self.assertTrue(
            self.check_binary(
                header,
                "darwin_arm64",
                "compiler:\n /usr/lib/libSystem.B.dylib (compatibility version 1)",
            )
        )

        with self.assertRaisesRegex(RuntimeError, "Non-system macOS"):

            self.check_binary(
                header,
                "darwin_arm64",
                "compiler:\n /opt/homebrew/lib/libgmp.dylib (compatibility version 1)",
            )

    def test_msys_identifies_native_windows(self):

        with (
            patch.object(host_platform.platform, "system", return_value="MSYS_NT-10.0"),
            patch.object(host_platform.platform, "machine", return_value="x86_64"),
        ):
            self.assertEqual(host_platform.native_system(), "windows_amd64")


class ReleaseTests(unittest.TestCase):

    def test_all_five_platforms_and_checksums_required(self):
        
        with tempfile.TemporaryDirectory() as temporary:

            root = Path(temporary)

            for system in host_platform.SYSTEMS:

                name = f"toolchain-riscv-16.2.0-picolibc-static-{system}.tar.gz"

                archive = root / name

                package = json.dumps({"version": "16.2.0", "system": [system]}).encode()

                with tarfile.open(archive, "w:gz") as tar:

                    info = tarfile.TarInfo("package.json")

                    info.size = len(package)

                    tar.addfile(info, io.BytesIO(package))

                checksum = archive.with_name(name + ".sha256")

                checksum.write_text(
                    f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {name}\n"
                )

            self.assertEqual(len(publish_release.release_files(root, "v16.2.0")), 10)

            checksum.write_text("invalid checksum")

            with self.assertRaisesRegex(RuntimeError, "Invalid checksum"):
                publish_release.release_files(root, "v16.2.0")

            archive.unlink()

            with self.assertRaisesRegex(RuntimeError, "Expected exactly one"):
                publish_release.release_files(root, "v16.2.0")

            # Gitea can publish its four platforms while GitHub still requires ARM64 macOS.
            gitea_systems = tuple(
                system for system in host_platform.SYSTEMS if system != "darwin_arm64"
            )

            self.assertEqual(
                len(publish_release.release_files(root, "v16.2.0", gitea_systems)), 8
            )

            (root / "toolchain-riscv-16.2.0-picolibc-static-linux_aarch64.tar.gz").unlink()

            with self.assertRaisesRegex(RuntimeError, "Expected exactly one"):
                publish_release.release_files(root, "v16.2.0", gitea_systems)

            with self.assertRaises(ValueError):
                publish_release.release_files(root, "../invalid")


class DateReleaseTests(unittest.TestCase):
    """Exercise tag allocation against simulated Gitea API responses."""

    def test_date_tag_and_collisions(self):
        for occupied in (False, True):
            with self.subTest(occupied=occupied):
                # Include an unpublished tag and a concurrent creator that wins
                # the POST race. Both must advance the suffix without overwrites.
                responses = []
                if occupied:
                    responses.extend([
                        io.BytesIO(b'{}'),
                        publish_release.urllib.error.HTTPError('https://example.test', 404, '', {}, None),
                        publish_release.urllib.error.HTTPError('https://example.test', 409, '', {}, None),
                        io.BytesIO(b'{}'),
                    ])
                responses.extend([
                    publish_release.urllib.error.HTTPError('https://example.test', 404, '', {}, None),
                    io.BytesIO(b'{}'),
                    publish_release.urllib.error.HTTPError('https://example.test', 404, '', {}, None),
                    io.BytesIO(b'{"id": 7}'),
                    io.BytesIO(b'{}'),
                ])
                with patch.dict(publish_release.os.environ, {"RELEASE_TOKEN": "test"}), \
                     patch.object(publish_release, "datetime") as clock, \
                     patch.object(publish_release.urllib.request, "urlopen", side_effect=responses) as api:
                    clock.now.return_value.strftime.return_value = "2026-11-23"
                    publish_release.publish("gitea", "https://example.test/gitea", "owner/repo",
                                            None, [], date_tag=True, target="a" * 40)
                    clock.now.assert_called_once_with(publish_release.timezone.utc)

                calls = [call.args[0] for call in api.call_args_list]
                tag = "2026-11-23-2" if occupied else "2026-11-23"
                created = [json.loads(req.data) for req in calls
                           if req.method == "POST" and req.full_url.endswith("/tags")]
                self.assertEqual(created[-1], {"tag_name": tag, "target": "a" * 40})
                draft = next(json.loads(req.data) for req in calls
                             if req.method == "POST" and req.full_url.endswith("/releases"))
                self.assertEqual(draft["tag_name"], tag)
                self.assertTrue(draft["draft"])
                self.assertFalse(draft["prerelease"])
                self.assertEqual(json.loads(calls[-1].data), {"draft": False})

    def test_tag_permission_error_is_not_retried(self):
        error = publish_release.urllib.error.HTTPError('https://example.test', 403, '', {}, None)
        with patch.dict(publish_release.os.environ, {"RELEASE_TOKEN": "test"}), \
             patch.object(publish_release.urllib.request, "urlopen", side_effect=error) as api:
            with self.assertRaises(publish_release.urllib.error.HTTPError):
                publish_release.publish("gitea", "https://example.test", "owner/repo",
                                        None, [], date_tag=True, target="a" * 40)
            self.assertEqual(api.call_count, 1)


class PublicationTests(unittest.TestCase):
    """Check credentials, multipart assets and the final draft visibility change."""

    def test_empty_token_never_contacts_api(self):
        for token in ("", "  "):
            with self.subTest(token=token), \
                 patch.dict(publish_release.os.environ, {"RELEASE_TOKEN": token}), \
                 patch.object(publish_release.urllib.request, "urlopen") as api:
                with self.assertRaisesRegex(ValueError, "RELEASE_TOKEN is empty"):
                    publish_release.publish("gitea", "https://example.test/gitea", "owner/repo",
                                            None, [], date_tag=True, target="a" * 40)
                api.assert_not_called()

    def test_auth_check_is_read_only_and_rejects_invalid_token(self):
        for unauthorized in (False, True):
            response = (publish_release.urllib.error.HTTPError('https://example.test', 401, '', {}, None)
                        if unauthorized else io.BytesIO(b'{"id": 1}'))
            with self.subTest(unauthorized=unauthorized), \
                 patch.dict(publish_release.os.environ, {"RELEASE_TOKEN": "test-job-token"}), \
                 patch.object(publish_release.urllib.request, "urlopen", side_effect=[response]) as api:
                if unauthorized:
                    with self.assertRaises(publish_release.urllib.error.HTTPError):
                        publish_release.publish("gitea", "https://example.test/gitea", "owner/repo",
                                                None, [], check_auth=True)
                else:
                    publish_release.publish("gitea", "https://example.test/gitea", "owner/repo",
                                            None, [], check_auth=True)
                request = api.call_args.args[0]
                self.assertEqual(request.method, "GET")
                self.assertEqual(request.full_url, "https://example.test/gitea/api/v1/repos/owner/repo")
                self.assertEqual(request.get_header("Authorization"), "token test-job-token")
                self.assertEqual(api.call_count, 1)

    def test_all_ten_assets_upload_before_publication(self):
        from email.parser import BytesParser
        from email.policy import default

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for system in host_platform.SYSTEMS:
                archive = root / f"toolchain-riscv-16.2.0-picolibc-static-{system}.tar.gz"
                package = json.dumps({"version": "16.2.0", "system": [system]}).encode()
                with tarfile.open(archive, "w:gz") as tar:
                    info = tarfile.TarInfo("package.json")
                    info.size = len(package)
                    tar.addfile(info, io.BytesIO(package))
                archive.with_name(archive.name + ".sha256").write_text(
                    f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n")
            files = publish_release.release_files(root, "16.2.0")
            self.assertEqual(len(files), 10)

            # Failure halfway through must leave the draft unpublished. Success
            # must send all ten original files before the single visibility PATCH.
            for fail_upload in (False, True):
                responses = [
                    publish_release.urllib.error.HTTPError('https://example.test', 404, '', {}, None),
                    io.BytesIO(b'{}'),
                    publish_release.urllib.error.HTTPError('https://example.test', 404, '', {}, None),
                    io.BytesIO(b'{"id": 42}'),
                ]
                responses += [io.BytesIO(b'{"id": 1}') for _ in range(4 if fail_upload else 10)]
                responses += ([publish_release.urllib.error.HTTPError('https://example.test', 500, '', {}, None)]
                              if fail_upload else [io.BytesIO(b'{}')])
                with self.subTest(fail_upload=fail_upload), \
                     patch.dict(publish_release.os.environ, {"RELEASE_TOKEN": "test-job-token"}), \
                     patch.object(publish_release.urllib.request, "urlopen", side_effect=responses) as api:
                    if fail_upload:
                        with self.assertRaises(publish_release.urllib.error.HTTPError):
                            publish_release.publish("gitea", "https://example.test/gitea", "owner/repo",
                                                    None, files, date_tag=True, target="b" * 40)
                    else:
                        publish_release.publish("gitea", "https://example.test/gitea", "owner/repo",
                                                None, files, date_tag=True, target="b" * 40)
                requests = [call.args[0] for call in api.call_args_list]
                uploads = [req for req in requests if "/assets?" in req.full_url]
                self.assertEqual(len(uploads), 5 if fail_upload else 10)
                for req, path in zip(uploads, files):
                    self.assertEqual(req.method, "POST")
                    self.assertEqual(req.get_header("Authorization"), "token test-job-token")
                    message = BytesParser(policy=default).parsebytes(
                        ("Content-Type: " + req.get_header("Content-type") + "\r\n\r\n").encode() + req.data)
                    parts = list(message.iter_parts())
                    self.assertEqual(len(parts), 1)
                    self.assertEqual(parts[0].get_param("name", header="content-disposition"), "attachment")
                    self.assertEqual(parts[0].get_filename(), path.name)
                    self.assertEqual(parts[0].get_payload(decode=True), path.read_bytes())
                patches = [req for req in requests if req.method == "PATCH"]
                self.assertEqual(len(patches), 0 if fail_upload else 1)
                if not fail_upload:
                    self.assertIs(patches[0], requests[-1])
                    self.assertEqual(json.loads(patches[0].data), {"draft": False})


if __name__ == "__main__":
    unittest.main()
