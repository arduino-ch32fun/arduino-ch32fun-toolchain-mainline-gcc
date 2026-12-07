#!/usr/bin/env python3
"""Compile with no host libraries/interpreters inside a relocated Linux chroot.

Uses an unprivileged user/mount namespace; no system mounts are changed.
"""

import argparse
from pathlib import Path
import subprocess
import sys
import shutil
import tempfile
from matrix import TARGETS, profile_targets


def run(*args):
    # Propagate any mount, compiler, or link failure immediately to the isolation test.
    subprocess.run(list(map(str, args)), check=True)


def main():

    # Select the installed toolchain and the internal flag used after entering private namespaces.
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--prefix", required=True, type=Path)
    parser.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    prefix = args.prefix.resolve()

    # Re-enter in private user/mount namespaces so the isolation test cannot
    # alter the caller's mounts. --inside prevents recursive namespace creation.
    if not args.inside:
        run("unshare", "--user", "--map-root-user", "--mount", sys.executable, Path(__file__).resolve(), "--prefix", prefix, "--inside")

        return

    # Prevent mount events in this test from propagating back to the host.
    run("mount", "--make-rprivate", "/")
    # Create an otherwise empty filesystem root and track successful mounts for cleanup.
    root = Path(tempfile.mkdtemp(prefix="ch32-static-"))
    mounted = []

    try:

        # Provide only the relocated toolchain, work storage, and minimal filesystem directories.
        for name in ("toolchain-relocated", "work", "tmp", "dev", "proc"):
            (root / name).mkdir()

        # Expose the toolchain under a different absolute path and remount it read-only.
        run("mount", "--bind", prefix, root / "toolchain-relocated")
        mounted.append(root / "toolchain-relocated")
        run("mount", "-o", "remount,bind,ro", root / "toolchain-relocated")

        # Supply only the device needed by compiler subprocesses.
        (root / "dev/null").touch()
        run("mount", "--bind", "/dev/null", root / "dev/null")
        mounted.append(root / "dev/null")

        # Create separate C and C++ translation units that require cross-language linking and stdio.
        work = root / "work"

        (work / "main.cpp").write_text("#include <cstdio>\n#include <cstdlib>\n" 'extern "C" int answer(void);\n' 'int main() { printf("%d", answer()); return 0; }\n')

        # Supply the C function referenced by the C++ application so direct and archived links share a payload.
        (work / "answer.c").write_text("int answer(void) { return 42; }\n")

        # Use paths inside the isolated root for every compiler tool.
        base = "/toolchain-relocated"
        cc = base + "/bin/riscv-none-elf-gcc"
        cxx = base + "/bin/riscv-none-elf-g++"
        ar = base + "/bin/riscv-none-elf-gcc-ar"
        nm = base + "/bin/riscv-none-elf-gcc-nm"
        ranlib = base + "/bin/riscv-none-elf-gcc-ranlib"

        # Query the compiler inside the empty root; host shared libraries cannot satisfy its startup dependencies.
        version = subprocess.check_output(["/usr/sbin/chroot", str(root), cc, "-dumpversion"], text=True).strip()

        # Exercise every shipped variant with size optimization and LTO enabled.
        for arch, abi in TARGETS:

            flags = [f"-march={arch}", f"-mabi={abi}", "-Oz", "-flto"]

            # Resolve the canonical multilib from inside isolation rather than relying on host paths.
            multi = subprocess.check_output(["/usr/sbin/chroot", str(root), cc, *flags, "-print-multi-directory"], text=True,).strip()

            # Test both threading profiles, skipping combinations the matrix does not require.
            for profile in ("single", "multi"):

                if (arch, abi) not in profile_targets(profile):
                    continue

                # Start with default single-profile selection and add explicit multi-profile paths when needed.
                common, cpp = [], []

                # Select multi-profile libraries and versioned ABI-specific C++ headers entirely inside the chroot.
                if profile == "multi":
                    p = base + "/riscv-none-elf/picolibc/multi"
                    common = ["-B" + p + "/lib/"]
                    headers = p + "/include/c++/" + version

                    cpp = [
                        "-nostdinc++",
                        "-isystem",
                        headers,
                        "-isystem",
                        headers + "/riscv-none-elf/" + multi,
                        "-isystem",
                        headers + "/backward",
                    ]

                    common += ["-isystem", p + "/include"]

                # Compile the C object with no access to host compilers, interpreters, or shared runtime libraries.
                run("/usr/sbin/chroot", root, cc, *flags, *common, "-c", "/work/answer.c", "-o", "/work/answer.o")

                # Archive the LTO object using the relocated GCC archive wrapper.
                run("/usr/sbin/chroot", root, ar, "rcs", "/work/libanswer.a", "/work/answer.o")

                # Build the archive index through the relocated wrapper before testing archive linking.
                run("/usr/sbin/chroot", root, ranlib, "/work/libanswer.a")

                # Both direct LTO objects and archived fat objects must link.
                for obj in ("/work/answer.o", "/work/libanswer.a"):

                    # Link the C++ caller against each object form using only packaged tools, headers, and runtimes.
                    run("/usr/sbin/chroot", root, cxx, *flags, "-fno-exceptions", *cpp, *common, "--oslib=dummyhost", "/work/main.cpp", obj, "-o", "/work/app.elf")

                    # Inspect unresolved symbols with the packaged GCC nm wrapper inside the same isolation.
                    result = subprocess.check_output(["/usr/sbin/chroot", str(root), nm, "-u", "/work/app.elf"], text=True)

                    # Reject strong unresolved symbols while allowing optional weak hooks.
                    if any(line.lstrip().startswith("U ") for line in result.splitlines()):
                        raise RuntimeError(result)

                # Report success only after both object and archive links pass for this target/profile.
                print(f"PASS {arch}/{abi} {profile}: relocated C/C++/LTO/archive links without host shared libraries", flush=True)
    finally:
        # Never recursively delete a directory until all mounts are detached.
        for mount in reversed(mounted):
            run("umount", mount)

        # Remove temporary probe files only after every bind mount has been unmounted.
        shutil.rmtree(root)


# Enter the namespace setup only when this script is executed directly.
if __name__ == "__main__":
    main()
