"""PlatformIO host identifiers and standalone executable validation."""

import os
import shlex
import platform
from pathlib import Path
import re
import subprocess

# These spellings are PlatformIO package identifiers, not compiler triples.
# In particular, Windows uses amd64 while Linux uses x86_64 for the same CPU.
SYSTEMS = (
    "windows_amd64",
    "linux_x86_64",
    "linux_aarch64",
    "darwin_x86_64",
    "darwin_arm64",
)


def native_system():
    """Translate OS and CPU names into PlatformIO package identifiers."""

    name = platform.system()

    # MSYS2 supplies the build shell, but its compiler produces native Windows tools.
    if name.startswith(("MSYS", "MINGW", "CYGWIN")):
        name = "Windows"

    os_name = {"Linux": "linux", "Darwin": "darwin", "Windows": "windows"}[name]

    cpu = platform.machine().lower()

    cpu = {"amd64": "x86_64", "aarch64": "arm64"}.get(cpu, cpu)

    if os_name == "windows" and cpu == "x86_64":
        cpu = "amd64"

    if os_name == "linux" and cpu == "arm64":
        cpu = "aarch64"

    result = f"{os_name}_{cpu}"

    if result not in SYSTEMS:
        raise RuntimeError(f"Unsupported host: {result}")

    return result


def verify(prefix, system=None):
    """Reject wrong architectures, script launchers, and nonportable host dependencies."""

    system = system or native_system()

    # Inspect executable headers without running foreign-host programs. This
    # makes dependency checks usable during Linux cross-builds as well as locally.
    checked = set()

    for directory in ("bin", "libexec", "lib", "riscv-none-elf/bin"):
        for entry in (Path(prefix) / directory).rglob("*"):

            if not entry.is_file():
                continue

            # Installed tool aliases can point to the same binary; inspect it once.
            path = entry.resolve()

            if path in checked:
                continue

            with path.open("rb") as stream:
                header = stream.read(64)

            if header.startswith(b"#!") and path.stat().st_mode & 0o111:
                raise RuntimeError(
                    f"Executable script requires an interpreter: {entry}"
                )

            # Linux tools must be fully static. Ignore RISC-V target object files.
            if header.startswith(b"\x7fELF"):
                endian = "little" if header[5] == 1 else "big"

                machine = int.from_bytes(header[18:20], endian)

                if machine == 243:  # RISC-V target libraries/objects.
                    continue

                expected = {"linux_x86_64": 62, "linux_aarch64": 183}.get(system)

                if machine != expected:
                    raise RuntimeError(f"Wrong host ELF architecture: {entry}")

                report = subprocess.check_output(
                    ["readelf", "-lW", "-dW", str(path)], text=True
                )

                if "INTERP" in report or "(NEEDED)" in report:
                    raise RuntimeError(f"Dynamic host dependency: {entry}\n{report}")

            # macOS needs Apple system libraries, but must not require Homebrew dylibs.
            elif header[:4] == b"\xcf\xfa\xed\xfe":
                expected = {"darwin_x86_64": 0x1000007, "darwin_arm64": 0x100000C}.get(
                    system
                )

                if int.from_bytes(header[4:8], "little") != expected:
                    raise RuntimeError(f"Wrong Mach-O architecture: {entry}")

                # Debian ships llvm-objdump, but not an unversioned llvm-otool.
                command = ["otool", "-L"]
                if os.environ.get("CH32_CROSS_HOST"):
                    command = ["llvm-objdump", "--macho", "--dylibs-used"]

                report = subprocess.check_output([*command, str(path)], text=True)

                dependencies = [
                    line.strip().split(" (", 1)[0] for line in report.splitlines()[1:]
                ]

                if any(
                    not dep.startswith(("/usr/lib/", "/System/Library/"))
                    for dep in dependencies
                ):
                    raise RuntimeError(
                        f"Non-system macOS dependency: {entry}\n{report}"
                    )

            # Windows system DLLs are allowed; MSYS2 and MinGW runtime DLLs are not.
            elif header.startswith(b"MZ"):
                if system != "windows_amd64":
                    raise RuntimeError(f"Unexpected Windows binary: {entry}")

                report = subprocess.check_output(
                    [os.environ.get("OBJDUMP", "objdump"), "-p", str(path)], text=True
                )

                if "file format pei-x86-64" not in report:
                    raise RuntimeError(f"Wrong Windows architecture: {entry}")

                allowed = {
                    "kernel32.dll",
                    "msvcrt.dll",
                    "ucrtbase.dll",
                    "advapi32.dll",
                    "shell32.dll",
                    "user32.dll",
                    "ws2_32.dll",
                    "bcrypt.dll",
                    "ntdll.dll",
                    "ole32.dll",
                }

                dependencies = re.findall(r"DLL Name:\s*(\S+)", report)

                for dependency in dependencies:

                    name = dependency.lower()

                    is_system_api = name.startswith(
                        ("api-ms-win-crt-", "api-ms-win-core-")
                    )

                    if name not in allowed and not is_system_api:
                        raise RuntimeError(
                            f"Non-system Windows dependency {dependency}: {entry}"
                        )
            else:
                continue

            checked.add(path)

    if not checked:
        raise RuntimeError("No host executables found")

    print(
        f"Checked {len(checked)} {system} binaries: standalone dependency policy passed."
    )

    return checked


def strip_host(path, system):
    """Remove host symbols and restore the signature required by macOS."""

    if system.startswith("darwin_") and os.environ.get("CH32_CROSS_HOST"):
        # Stripping would invalidate the ad-hoc signature emitted by the linker.
        # Cross-built macOS tools already use -g0; preserve their signed image.
        return

    if system.startswith("darwin_"):
        subprocess.run(["strip", "-S", "-x", str(path)], check=True)

        subprocess.run(["codesign", "--force", "--sign", "-", str(path)], check=True)
    else:
        subprocess.run(
            [*shlex.split(os.environ.get("STRIP", "strip")), "--strip-all", str(path)],
            check=True,
        )
