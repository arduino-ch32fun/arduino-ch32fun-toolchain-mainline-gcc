"""Exercise source isolation and patch failures without downloading toolchains."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, call, patch

# Load the build entry point as a module so tests can exercise its orchestration without running main().
spec = importlib.util.spec_from_file_location("build", Path(__file__).resolve().parents[1] / "scripts/build.py")

# Create the module object before executing its definitions.
build = importlib.util.module_from_spec(spec)

# Initialize constants and helpers using the real repository matrix.
spec.loader.exec_module(build)


class PreparationTests(unittest.TestCase):
    """Use tiny Git repositories to test source isolation and interrupted resumes.

    Build commands are intercepted; these tests do not compile a toolchain."""

    def setUp(self):

        # Give every test independent repositories and build outputs, cleaned up even on failure.
        self.temp = tempfile.TemporaryDirectory()

        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

        # Redirect preparation into the isolated fixture and restore it after the test.
        original = build.ROOT

        self.addCleanup(setattr, build, "ROOT", original)
        build.ROOT = self.root

        # Create the parent repository whose index will hold the component source pins.
        self.git(self.root, "init", "-q")

        # Model each upstream with a tiny committed file; no compiler download or compilation is needed.
        for name in build.COMPONENTS:

            # Place the fixture upstream where the builder normally expects its source submodule.
            source = self.root / "sources" / name

            source.mkdir(parents=True)

            # Commit a known baseline so preparation can clone the pin independently of later worktree edits.
            self.git(source, "init", "-q")
            (source / "example").write_text("original\n")
            self.git(source, "add", "example")

            # Use fixture-local commit identity without changing the user's Git configuration.
            self.git(source, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")

            # Capture the committed baseline and register it as the parent repository's submodule pin.
            revision = self.git(source, "rev-parse", "HEAD").strip()

            self.git(self.root, "update-index", "--add", "--cacheinfo", f"160000,{revision},sources/{name}")

            # Give every component a valid series file, with no changes unless a test adds them.
            patches = self.root / "patches" / name

            patches.mkdir(parents=True)
            (patches / "series").write_text("")

        # Use one observable GCC change to test our destination selection, patch ordering, and resume checks.
        # The fixture exercises build.py's orchestration; it is not a test of Git's patch algorithm.
        self.patch = self.root / "patches" / "gcc" / "test.patch"

        # Make the cloned file visibly differ from upstream so assertions can identify which tree was patched.
        self.patch.write_text("diff --git a/example b/example\n--- a/example\n+++ b/example\n@@ -1 +1 @@\n-original\n+patched\n")

        # Register the fixture patch through the same series reader used by real builds, including a comment line.
        (self.patch.parent / "series").write_text("# test\ntest.patch\n")

    def git(self, cwd, *args):

        # Run fixture Git operations and return their output while suppressing routine Git diagnostics.
        return subprocess.check_output(["git", *args], cwd=cwd, text=True, stderr=subprocess.DEVNULL)

    def test_isolated_patch_and_resume(self):

        # Choose the original GCC worktree so the test can detect accidental modification by prepare().
        source = self.root / "sources" / "gcc" / "example"

        source.write_text("local edits\n")  # Preparation must leave the original checkout untouched.

        # Freeze the initial pins and patch hashes before creating the separate build.
        manifest = {"sources": build.inputs()}
        destination = self.root / "build"

        # Prepare the private clone while the original worktree contains deliberate uncommitted edits.
        build.prepare(destination, manifest)

        # The original edits must survive: the builder must patch its private clone, not the source checkout.
        self.assertEqual(source.read_text(), "local edits\n")

        # The private clone must contain the patch applied to committed upstream contents.
        self.assertEqual((destination / "src/gcc/example").read_text(), "patched\n")

        # Repeat preparation with identical inputs to exercise the completed-component resume path.
        build.prepare(destination, manifest)

        # Resuming must preserve the recorded input identity.
        self.assertEqual(json.loads((destination / "manifest.json").read_text()), manifest)

        # Change the patch bytes without changing its filename; content hashes must invalidate resume.
        self.patch.write_text(self.patch.read_text().replace("+patched", "+changed"))

        # Require rejection before stale prepared sources can be reused with a new patch.
        with self.assertRaisesRegex(RuntimeError, "inputs changed"):
            build.prepare(destination, {"sources": build.inputs()})

    def test_bad_patch_stops_preparation(self):

        # Make the patch inapplicable to verify that our wrapper propagates failure and does not mark completion.
        self.patch.write_text(self.patch.read_text().replace("-original", "-missing"))

        # The failed patch command must stop preparation instead of allowing an unpatched build to continue.
        with self.assertRaises(subprocess.CalledProcessError):
            build.prepare(self.root / "build", {"sources": build.inputs()})

        # A failed component must not acquire the ready marker that a later resume would trust.
        self.assertFalse((self.root / "build/.gcc-prepared").exists())

    def test_patch_with_windows_line_ending_defaults(self):

        # Simulate a Windows user's global CRLF conversion setting without modifying their actual configuration.
        config = self.root / "global.gitconfig"

        # Enable conversion in the isolated global config and choose a fresh build destination.
        config.write_text("[core]\n\tautocrlf = true\n")
        destination = self.root / "build"

        # Run preparation under the hostile line-ending default to exercise its clone-local override.
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config)}):
            build.prepare(destination, {"sources": build.inputs()})

        # Patched source bytes must remain LF so the same patch series works on every host.
        self.assertEqual((destination / "src/gcc/example").read_bytes(), b"patched\n")

        # Verify the clone itself stores the override, rather than relying on the current environment.
        self.assertEqual(self.git(destination / "src/gcc", "config", "--local", "core.autocrlf").strip(), "false")

    def test_patch_path_cannot_escape_directory(self):
        # Put a parent-directory traversal in the series to exercise the patch-path boundary check.
        (self.patch.parent / "series").write_text("../../elsewhere.patch\n")

        # Reject the escaped path before trying to read or apply anything outside the component patches.
        with self.assertRaisesRegex(RuntimeError, "Invalid patch"):
            build.patches("gcc")

    def test_binutils_only_can_resume_as_full_preparation(self):
        # Use one destination for a partial preparation followed by a full preparation.
        destination = self.root / "build"

        manifest = {"sources": build.inputs()}

        # Prepare only binutils so GCC should still be absent.
        build.prepare(destination, manifest, ("binutils",))
        # Confirm the requested component is complete and the unrequested component was not prepared.
        self.assertTrue((destination / ".binutils-prepared").exists())
        self.assertFalse((destination / "src/gcc").exists())

        # Resume the same manifest with all components; the existing binutils preparation should remain usable.
        build.prepare(destination, manifest)

        # Confirm the full resume prepared and patched the previously absent GCC sources.
        self.assertEqual((destination / "src/gcc/example").read_text(), "patched\n")

    def test_build_all_runs_profiles_only_after_successful_base_build(self):
        # Exercise the CLI without compiling; record both stages together to verify their order.

        for failed in (False, True):

            with self.subTest(base_build_failed=failed):
                destination = self.root / ("failed-build" if failed else "complete-build")
                stages = Mock()
                profile_module = Mock(build_profiles=stages.profiles)

                # A failed base compiler build must prevent the profile stage from running.
                if failed:
                    stages.toolchain.side_effect = RuntimeError("Base build failed")

                with (
                    patch.object(build.sys, "argv", ["build.py", "build_all", "--build-dir", str(destination), "-j8", "--static-host"]),
                    patch.object(build.platform, "system", return_value="Linux"),
                    patch.object(build, "build_toolchain", stages.toolchain),
                    patch.dict(build.sys.modules, {"build_profiles": profile_module}),
                ):
                    if failed:
                        with self.assertRaisesRegex(RuntimeError, "Base build failed"):
                            build.main()
                    else:
                        build.main()

                # Forward the directory, parallelism, and host policy to the full base build.
                expected = [call.toolchain(destination, 8, stop_after="build", static_host=True, standalone_host=False)]

                # Only a successful base build may proceed to the same directory's extra libraries.
                if not failed:
                    expected.append(call.profiles(destination, 8))

                self.assertEqual(stages.mock_calls, expected)

    def test_gcc_stage_stops_before_picolibc(self):
        # Capture stage commands in a temporary build instead of invoking actual compiler builds.

        destination = self.root / "build"

        # Request the GCC-only stop point and record every command it would run.
        with patch.object(build, "run") as run:
            build.build_toolchain(destination, 2, stop_after="gcc")

        # Normalize recorded Path arguments so assertions compare the intended command sequence.
        commands = [tuple(map(str, call.args)) for call in run.call_args_list]

        # Isolate configuration calls to distinguish binutils and bootstrap GCC from later stages.
        configure_commands = [
            command for command in commands if command[0].endswith("/configure")
        ]

        # Only binutils and bootstrap GCC should configure; no final GCC or libc stage belongs here.
        self.assertEqual(len(configure_commands), 2)
        self.assertTrue(configure_commands[0][0].endswith("/src/binutils/configure"))
        self.assertTrue(configure_commands[1][0].endswith("/src/gcc/configure"))
        # The bootstrap stage must supply both language drivers and libgcc, then stop after their installation.
        self.assertIn("--enable-languages=c,c++", configure_commands[1])
        self.assertIn(("make", "-j2", "all-gcc", "all-target-libgcc"), commands)
        self.assertEqual(commands[-1], ("make", "-j2", "install-gcc", "install-target-libgcc"))

    def test_static_host_flags_do_not_leak_to_target(self):
        # Capture a static-host build to check that host-link settings stay out of target-library flags.
        
        with patch.object(build, "run") as run:
            build.build_toolchain(self.root / "static", 36, stop_after="gcc", static_host=True)

        # Separate configure invocations from make invocations because their static-link flags differ.
        calls = run.call_args_list
        configure = [c for c in calls if str(c.args[0]).endswith("/configure")]

        # Every host configure must request static linking while explicitly clearing target linker flags.
        for call in configure:

            self.assertIn("LDFLAGS=-static", call.args)
            self.assertIn("LDFLAGS_FOR_TARGET=", call.args)
            self.assertIn("--without-zstd", call.args)

        # Inspect make flags separately: Libtool's -all-static is valid only for binutils links.
        makes = [c for c in calls if c.args[0] == "make"]

        # Reject a global -all-static setting and require AM_LDFLAGS only in the binutils object directory.
        for call in makes:

            self.assertNotIn("LDFLAGS=-all-static", call.args)

            self.assertEqual("AM_LDFLAGS=-all-static" in call.args, call.kwargs["cwd"].name == "binutils")

    def test_picolibc_build_is_separate_and_precedes_final_gcc(self):
        # Exercise the full stage plan with mocked commands and a simple default multilib query.
        destination = self.root / "pico"

        with (
            patch.object(build, "run") as run,
            patch.object(build, "output", return_value="."),
        ):
            build.build_toolchain(destination, 36)

        # Extract configuration calls to check bootstrap, libc, and final C++ runtime ordering.
        calls = run.call_args_list
        configure = [c for c in calls if str(c.args[0]).endswith("/configure")]

        # Require distinct bootstrap and final GCC object trees around the binutils stage.
        self.assertEqual([c.kwargs["cwd"].name for c in configure], ["binutils", "gcc-bootstrap", "gcc-final"])

        # Both GCC stages must use picolibc conventions even though the bootstrap has no libc headers yet.
        for c in configure[1:]:
            self.assertIn("--with-picolibc", c.args)

        # List the intended compiler multilib entries independently so missing or extra variants are visible.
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

        # Check both GCC stages against the same matrix and default architecture/ABI.
        for configuration in (configure[1], configure[2]):

            matrix = next(arg.split("=", 1)[1] for arg in configuration.args[1:] if arg.startswith("--with-multilib-generator="))

            # Require the complete multilib set without depending on its serialized ordering.
            self.assertEqual(set(matrix.split(";")), expected)
            self.assertIn("--with-arch=rv32imac", configuration.args)
            self.assertIn("--with-abi=ilp32", configuration.args)

        # Only bootstrap GCC may configure without target headers; final GCC must see installed libc.
        self.assertIn("--without-headers", configure[1].args)
        self.assertNotIn("--without-headers", configure[2].args)

        # Apply C++ runtime size settings only to the stage that actually builds that runtime.
        for option in build.LIBSTDCXX_OPTIONS:

            self.assertIn(option, configure[2].args)
            self.assertNotIn(option, configure[1].args)

        # Locate Meson configuration to verify the small single-thread libc feature policy.
        setup = next(c for c in calls if c.args[:2] == ("meson", "setup"))

        # Require the selected threading and formatted-I/O reductions in the actual Meson command.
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

        # Locate libc installation so the test can prove it precedes final GCC configuration.
        install = next(c for c in calls if c.args[:2] == ("meson", "install"))

        # Final C++ runtime configuration must observe the already-installed picolibc headers.
        self.assertLess(calls.index(install), calls.index(configure[-1]))
        # Find the Meson compile step to check job propagation independently of configuration.
        compile_call = next(c for c in calls if c.args[:2] == ("meson", "compile"))

        # Preserve the requested parallelism and write explicit -Oz flags into the Meson machine file.
        self.assertEqual(compile_call.args[-2:], ("-j", 36))
        self.assertIn("'-Oz'", (destination / "picolibc-cross.ini").read_text())

    def test_picolibc_multi_profile_changes_only_threading_options(self):
        # Compare profile options before running the multi-profile stage to detect unrelated policy changes.
        single = build.picolibc_options("single")
        multi = build.picolibc_options("multi")

        # Only the four threading-related options may differ, with replacements rather than duplicate additions.
        self.assertEqual(set(multi) - set(single), {"-Dsingle-thread=false", "-Dstdio-locking=true", "-Dthread-local-storage=true", "-Dthread-local-storage-api=true",})
        self.assertEqual(len(multi), len(single))
        # Prepare a separate multi-profile build and a custom installation root.
        destination = self.root / "pico-multi"

        destination.mkdir()
        install = self.root / "shared-install/riscv-none-elf/picolibc/multi"

        # Mock compiler directory queries with their requested architecture so the chosen matrix is observable.
        with (
            patch.object(build, "run") as run,
            patch.object(build, "output", side_effect=lambda *args: args[1].split("=", 1)[1]) as output,
        ):
            build.build_picolibc(destination, 36, {}, "multi", install)

        # Collect the actual Meson setup and every architecture queried from the compiler.
        setup = next(c for c in run.call_args_list if c.args[:2] == ("meson", "setup"))
        requested = {call.args[1].split("=", 1)[1] for call in output.call_args_list}

        # Require the seven multi-profile variants, excluding both reduced-register rv32e variants.
        self.assertEqual(len(requested), 7)
        self.assertNotIn("rv32ec_xwchc", requested)
        self.assertNotIn("rv32ec_zmmul_xwchc", requested)
        self.assertIn("rv32imac_zba_zbb_zbs_zvbb_zve64x_xwchc", requested)

        # Extract the explicit multilib selection passed to Meson.
        selection = next(arg for arg in setup.args if str(arg).startswith("-Dmultilib-list="))

        # Require queried variants, unique profile options, custom prefix, and Meson-only execution.
        self.assertEqual(set(selection.split("=", 1)[1].split(",")), requested)
        self.assertLessEqual(set(multi), set(setup.args))
        self.assertIn(f"--prefix={install}", setup.args)
        self.assertTrue(all(sum(str(arg).startswith(option.split("=")[0] + "=") for arg in setup.args) == 1 for option in multi))
        self.assertTrue(all(c.args[0] == "meson" for c in run.call_args_list))

        # A misspelled profile must fail clearly rather than silently selecting single-thread defaults.
        with self.assertRaisesRegex(ValueError, "Unknown picolibc profile"):
            build.picolibc_options("invalid")


# Allow this test module to run directly as well as through unittest discovery.
if __name__ == "__main__":
    unittest.main()
