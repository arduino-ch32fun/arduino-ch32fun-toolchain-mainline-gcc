"""Exercise source isolation and patch failures without downloading toolchains."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "build", Path(__file__).resolve().parents[1] / "scripts/build.py"
)

build = importlib.util.module_from_spec(spec)

spec.loader.exec_module(build)


class PreparationTests(unittest.TestCase):
    """Use tiny Git repositories to test source isolation and interrupted resumes.

    Build commands are intercepted; these tests do not compile a toolchain."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()

        self.addCleanup(self.temp.cleanup)

        self.root = Path(self.temp.name)

        original = build.ROOT

        self.addCleanup(setattr, build, "ROOT", original)

        build.ROOT = self.root

        self.git(self.root, "init", "-q")

        for name in build.COMPONENTS:

            source = self.root / "sources" / name

            source.mkdir(parents=True)

            self.git(source, "init", "-q")

            (source / "example").write_text("original\n")

            self.git(source, "add", "example")

            self.git(
                source,
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-qm",
                "fixture",
            )

            revision = self.git(source, "rev-parse", "HEAD").strip()

            self.git(
                self.root,
                "update-index",
                "--add",
                "--cacheinfo",
                f"160000,{revision},sources/{name}",
            )

            patches = self.root / "patches" / name

            patches.mkdir(parents=True)

            (patches / "series").write_text("")

        self.patch = self.root / "patches" / "gcc" / "test.patch"

        self.patch.write_text(
            "diff --git a/example b/example\n--- a/example\n+++ b/example\n@@ -1 +1 @@\n-original\n+patched\n"
        )

        (self.patch.parent / "series").write_text("# test\ntest.patch\n")

    def git(self, cwd, *args):
        return subprocess.check_output(
            ["git", *args], cwd=cwd, text=True, stderr=subprocess.DEVNULL
        )

    def test_isolated_patch_and_resume(self):
        source = self.root / "sources" / "gcc" / "example"

        source.write_text("local edits\n")

        manifest = {"sources": build.inputs()}

        destination = self.root / "build"

        build.prepare(destination, manifest)

        self.assertEqual(source.read_text(), "local edits\n")
        self.assertEqual((destination / "src/gcc/example").read_text(), "patched\n")

        build.prepare(destination, manifest)

        self.assertEqual(
            json.loads((destination / "manifest.json").read_text()), manifest
        )

        self.patch.write_text(self.patch.read_text().replace("+patched", "+changed"))

        with self.assertRaisesRegex(RuntimeError, "inputs changed"):
            build.prepare(destination, {"sources": build.inputs()})

    def test_bad_patch_stops_preparation(self):
        self.patch.write_text(self.patch.read_text().replace("-original", "-missing"))

        with self.assertRaises(subprocess.CalledProcessError):
            build.prepare(self.root / "build", {"sources": build.inputs()})

        self.assertFalse((self.root / "build/.gcc-prepared").exists())

    def test_patch_with_windows_line_ending_defaults(self):
        config = self.root / "global.gitconfig"

        config.write_text("[core]\n\tautocrlf = true\n")

        destination = self.root / "build"

        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config)}):
            build.prepare(destination, {"sources": build.inputs()})

        self.assertEqual((destination / "src/gcc/example").read_bytes(), b"patched\n")

        self.assertEqual(
            self.git(destination / "src/gcc", "config", "--local", "core.autocrlf").strip(),
            "false",
        )

    def test_patch_path_cannot_escape_directory(self):
        (self.patch.parent / "series").write_text("../../elsewhere.patch\n")

        with self.assertRaisesRegex(RuntimeError, "Invalid patch"):
            build.patches("gcc")

    def test_binutils_only_can_resume_as_full_preparation(self):
        destination = self.root / "build"

        manifest = {"sources": build.inputs()}

        build.prepare(destination, manifest, ("binutils",))

        self.assertTrue((destination / ".binutils-prepared").exists())
        self.assertFalse((destination / "src/gcc").exists())

        build.prepare(destination, manifest)

        self.assertEqual((destination / "src/gcc/example").read_text(), "patched\n")

    def test_gcc_stage_stops_before_picolibc(self):
        destination = self.root / "build"

        with patch.object(build, "run") as run:
            build.build_toolchain(destination, 2, stop_after="gcc")

        commands = [tuple(map(str, call.args)) for call in run.call_args_list]

        configure_commands = [
            command for command in commands if command[0].endswith("/configure")
        ]

        self.assertEqual(len(configure_commands), 2)
        self.assertTrue(configure_commands[0][0].endswith("/src/binutils/configure"))
        self.assertTrue(configure_commands[1][0].endswith("/src/gcc/configure"))
        self.assertIn("--enable-languages=c,c++", configure_commands[1])
        self.assertIn(("make", "-j2", "all-gcc", "all-target-libgcc"), commands)
        self.assertEqual(
            commands[-1], ("make", "-j2", "install-gcc", "install-target-libgcc")
        )

    def test_static_host_flags_do_not_leak_to_target(self):
        with patch.object(build, "run") as run:
            build.build_toolchain(
                self.root / "static", 36, stop_after="gcc", static_host=True
            )

        calls = run.call_args_list

        configure = [c for c in calls if str(c.args[0]).endswith("/configure")]

        for call in configure:

            self.assertIn("LDFLAGS=-static", call.args)
            self.assertIn("LDFLAGS_FOR_TARGET=", call.args)
            self.assertIn("--without-zstd", call.args)

        makes = [c for c in calls if c.args[0] == "make"]

        for call in makes:

            self.assertNotIn("LDFLAGS=-all-static", call.args)

            self.assertEqual(
                "AM_LDFLAGS=-all-static" in call.args,
                call.kwargs["cwd"].name == "binutils",
            )

    def test_picolibc_build_is_separate_and_precedes_final_gcc(self):
        destination = self.root / "pico"

        with (
            patch.object(build, "run") as run,
            patch.object(build, "output", return_value="."),
        ):
            build.build_toolchain(destination, 36)

        calls = run.call_args_list

        configure = [c for c in calls if str(c.args[0]).endswith("/configure")]

        self.assertEqual(
            [c.kwargs["cwd"].name for c in configure],
            ["binutils", "gcc-bootstrap", "gcc-final"],
        )

        for c in configure[1:]:
            self.assertIn("--with-picolibc", c.args)

        expected = {
            "rv32ec_xwchc-ilp32e--",
            "rv32imc_xwchc-ilp32--",
            "rv32imac_xwchc-ilp32--",
            "rv32imac-ilp32--",
            "rv32imafc_xwchc-ilp32f--",
            "rv32ec_zmmul_xwchc-ilp32e--",
            "rv32imc_zba_zbb_zbs_xwchc-ilp32--",
            "rv32imafc_zba_zbb_zbs_xwchc-ilp32f--",
            "rv32imac_zba_zbb_zbs_zvbb_zve64x_xwchc-ilp32--",
        }

        for configuration in (configure[1], configure[2]):

            matrix = next(
                arg.split("=", 1)[1]
                for arg in configuration.args[1:]
                if arg.startswith("--with-multilib-generator=")
            )

            self.assertEqual(set(matrix.split(";")), expected)
            self.assertIn("--with-arch=rv32imac", configuration.args)
            self.assertIn("--with-abi=ilp32", configuration.args)

        self.assertIn("--without-headers", configure[1].args)
        self.assertNotIn("--without-headers", configure[2].args)

        for option in build.LIBSTDCXX_OPTIONS:

            self.assertIn(option, configure[2].args)
            self.assertNotIn(option, configure[1].args)

        setup = next(c for c in calls if c.args[:2] == ("meson", "setup"))

        for option in (
            "-Dsingle-thread=true",
            "-Dthread-local-storage=false",
            "-Dformat-default=integer",
            "-Dio-long-long=false",
            "-Dio-long-double=false",
            "-Dio-c99-formats=false",
            "-Dio-pos-args=false",
            "-Dmb-capable=false",
        ):
            self.assertIn(option, setup.args)

        install = next(c for c in calls if c.args[:2] == ("meson", "install"))

        self.assertLess(calls.index(install), calls.index(configure[-1]))

        compile_call = next(c for c in calls if c.args[:2] == ("meson", "compile"))

        self.assertEqual(compile_call.args[-2:], ("-j", 36))
        self.assertIn("'-Oz'", (destination / "picolibc-cross.ini").read_text())

    def test_picolibc_multi_profile_changes_only_threading_options(self):
        single = build.picolibc_options("single")

        multi = build.picolibc_options("multi")

        self.assertEqual(
            set(multi) - set(single),
            {
                "-Dsingle-thread=false",
                "-Dstdio-locking=true",
                "-Dthread-local-storage=true",
                "-Dthread-local-storage-api=true",
            },
        )
        self.assertEqual(len(multi), len(single))

        destination = self.root / "pico-multi"

        destination.mkdir()

        install = self.root / "shared-install/riscv-none-elf/picolibc/multi"

        with (
            patch.object(build, "run") as run,
            patch.object(
                build, "output", side_effect=lambda *args: args[1].split("=", 1)[1]
            ) as output,
        ):
            build.build_picolibc(destination, 36, {}, "multi", install)

        setup = next(c for c in run.call_args_list if c.args[:2] == ("meson", "setup"))

        requested = {call.args[1].split("=", 1)[1] for call in output.call_args_list}

        self.assertEqual(len(requested), 7)
        self.assertNotIn("rv32ec_xwchc", requested)
        self.assertNotIn("rv32ec_zmmul_xwchc", requested)
        self.assertIn("rv32imac_zba_zbb_zbs_zvbb_zve64x_xwchc", requested)

        selection = next(
            arg for arg in setup.args if str(arg).startswith("-Dmultilib-list=")
        )

        self.assertEqual(set(selection.split("=", 1)[1].split(",")), requested)
        self.assertLessEqual(set(multi), set(setup.args))
        self.assertIn(f"--prefix={install}", setup.args)
        self.assertTrue(
            all(
                sum(
                    str(arg).startswith(option.split("=")[0] + "=")
                    for arg in setup.args
                )
                == 1
                for option in multi
            )
        )
        self.assertTrue(all(c.args[0] == "meson" for c in run.call_args_list))

        with self.assertRaisesRegex(ValueError, "Unknown picolibc profile"):
            build.picolibc_options("invalid")


if __name__ == "__main__":
    unittest.main()
