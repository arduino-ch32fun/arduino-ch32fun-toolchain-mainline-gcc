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
    subprocess.run(list(map(str, args)), check=True)


def main():

    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("--prefix", required=True, type=Path)
    parser.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)

    args = parser.parse_args()

    prefix = args.prefix.resolve()

    # Re-enter in private user/mount namespaces so the isolation test cannot
    # alter the caller's mounts. --inside prevents recursive namespace creation.
    if not args.inside:
        run(
            "unshare",
            "--user",
            "--map-root-user",
            "--mount",
            sys.executable,
            Path(__file__).resolve(),
            "--prefix",
            prefix,
            "--inside",
        )

        return

    # Prevent mount events in this test from propagating back to the host.
    run("mount", "--make-rprivate", "/")

    root = Path(tempfile.mkdtemp(prefix="ch32-static-"))

    mounted = []

    try:
        
        for name in ("toolchain-relocated", "work", "tmp", "dev", "proc"):
            (root / name).mkdir()

        run("mount", "--bind", prefix, root / "toolchain-relocated")

        mounted.append(root / "toolchain-relocated")

        run("mount", "-o", "remount,bind,ro", root / "toolchain-relocated")

        (root / "dev/null").touch()

        run("mount", "--bind", "/dev/null", root / "dev/null")

        mounted.append(root / "dev/null")

        work = root / "work"

        (work / "main.cpp").write_text(
            "#include <cstdio>\n#include <cstdlib>\n"
            'extern "C" int answer(void);\n'
            'int main() { printf("%d", answer()); return 0; }\n'
        )

        (work / "answer.c").write_text("int answer(void) { return 42; }\n")

        base = "/toolchain-relocated"

        cc = base + "/bin/riscv-none-elf-gcc"

        cxx = base + "/bin/riscv-none-elf-g++"

        ar = base + "/bin/riscv-none-elf-gcc-ar"

        nm = base + "/bin/riscv-none-elf-gcc-nm"

        ranlib = base + "/bin/riscv-none-elf-gcc-ranlib"

        version = subprocess.check_output(
            ["/usr/sbin/chroot", str(root), cc, "-dumpversion"], text=True
        ).strip()

        for arch, abi in TARGETS:

            flags = [f"-march={arch}", f"-mabi={abi}", "-Oz", "-flto"]

            multi = subprocess.check_output(
                ["/usr/sbin/chroot", str(root), cc, *flags, "-print-multi-directory"],
                text=True,
            ).strip()

            for profile in ("single", "multi"):

                if (arch, abi) not in profile_targets(profile):
                    continue

                common, cpp = [], []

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

                run(
                    "/usr/sbin/chroot",
                    root,
                    cc,
                    *flags,
                    *common,
                    "-c",
                    "/work/answer.c",
                    "-o",
                    "/work/answer.o",
                )

                run(
                    "/usr/sbin/chroot",
                    root,
                    ar,
                    "rcs",
                    "/work/libanswer.a",
                    "/work/answer.o",
                )

                run("/usr/sbin/chroot", root, ranlib, "/work/libanswer.a")

                # Both direct LTO objects and archived fat objects must link.
                for obj in ("/work/answer.o", "/work/libanswer.a"):

                    run(
                        "/usr/sbin/chroot",
                        root,
                        cxx,
                        *flags,
                        "-fno-exceptions",
                        *cpp,
                        *common,
                        "--oslib=dummyhost",
                        "/work/main.cpp",
                        obj,
                        "-o",
                        "/work/app.elf",
                    )

                    result = subprocess.check_output(
                        ["/usr/sbin/chroot", str(root), nm, "-u", "/work/app.elf"],
                        text=True,
                    )

                    if any(
                        line.lstrip().startswith("U ") for line in result.splitlines()
                    ):
                        raise RuntimeError(result)

                print(
                    f"PASS {arch}/{abi} {profile}: relocated C/C++/LTO/archive links without host shared libraries",
                    flush=True,
                )
    finally:
        # Never recursively delete a directory until all mounts are detached.
        for mount in reversed(mounted):
            run("umount", mount)

        shutil.rmtree(root)


if __name__ == "__main__":
    main()
