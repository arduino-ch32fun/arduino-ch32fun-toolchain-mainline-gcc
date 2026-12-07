"""PlatformIO host identifiers and standalone executable validation."""

import os
import platform
from pathlib import Path
import re
import subprocess

# These spellings are PlatformIO package identifiers, not compiler triples.
# In particular, Windows uses amd64 while Linux uses x86_64 for the same CPU.
SYSTEMS = (
    "windows_amd64",
    "windows_x86",
    "windows_arm64",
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

    # Normalize operating-system and CPU aliases before choosing PlatformIO's exact spelling.
    os_name = {"Linux": "linux", "Darwin": "darwin", "Windows": "windows"}[name]
    cpu = platform.machine().lower()
    cpu = {"amd64": "x86_64", "aarch64": "arm64"}.get(cpu, cpu)

    # Map common x86 CPU names to Windows package identifiers.
    if os_name == "windows":
        cpu = {"x86_64": "amd64", "i386": "x86", "i686": "x86"}.get(cpu, cpu)

    # Linux package identifiers use aarch64 for the CPU otherwise normalized as arm64.
    if os_name == "linux" and cpu == "arm64":
        cpu = "aarch64"

    # Reject unsupported OS/CPU pairs rather than labeling a package incorrectly.
    result = f"{os_name}_{cpu}"

    if result not in SYSTEMS:
        raise RuntimeError(f"Unsupported host: {result}")

    return result


def verify(prefix, system=None):
    """Reject wrong architectures, script launchers, and nonportable host dependencies."""

    # Use an explicit foreign host when cross-validating, otherwise detect the current host.
    system = system or native_system()

    # Inspect executable headers without running foreign-host programs. This
    # makes dependency checks usable during Linux cross-builds as well as locally.
    checked = set()

    for directory in ("bin", "libexec", "lib", "riscv-none-elf/bin"):
        for entry in (Path(prefix) / directory).rglob("*"):

            # Skip directories and dangling aliases; only readable file contents can be inspected.
            if not entry.is_file():
                continue

            # Installed tool aliases can point to the same binary; inspect it once.
            path = entry.resolve()

            if path in checked:
                continue

            # Read enough header bytes to identify format and architecture without loading the full binary.
            with path.open("rb") as stream:
                header = stream.read(64)

            # A standalone release must not rely on a shell or Python to launch its tools.
            if header.startswith(b"#!") and path.stat().st_mode & 0o111:
                raise RuntimeError(f"Executable script requires an interpreter: {entry}")

            # Linux tools must be fully static. Ignore RISC-V target object files.
            if header.startswith(b"\x7fELF"):
                endian = "little" if header[5] == 1 else "big"
                machine = int.from_bytes(header[18:20], endian)

                if machine == 243:  # RISC-V target libraries/objects.
                    continue

                # Match the ELF machine ID to the package's advertised Linux CPU.
                expected = {"linux_x86_64": 62, "linux_aarch64": 183}.get(system)

                if machine != expected:
                    raise RuntimeError(f"Wrong host ELF architecture: {entry}")

                # Inspect program headers and dynamic tags for an interpreter or shared-library requirement.
                report = subprocess.check_output(["readelf", "-lW", "-dW", str(path)], text=True)

                if "INTERP" in report or "(NEEDED)" in report:
                    raise RuntimeError(f"Dynamic host dependency: {entry}\n{report}")

            # macOS needs Apple system libraries, but must not require Homebrew dylibs.
            elif header[:4] == b"\xcf\xfa\xed\xfe":
                # Check the Mach-O CPU field against the advertised macOS architecture.
                expected = {"darwin_x86_64": 0x1000007, "darwin_arm64": 0x100000C}.get(system)

                if int.from_bytes(header[4:8], "little") != expected:
                    raise RuntimeError(f"Wrong Mach-O architecture: {entry}")

                # Debian ships llvm-objdump, but not an unversioned llvm-otool.
                command = ["otool", "-L"]

                if os.environ.get("CH32_CROSS_HOST"):
                    command = ["llvm-objdump", "--macho", "--dylibs-used"]

                report = subprocess.check_output([*command, str(path)], text=True)

                # Ignore the report heading and strip version annotations before checking library paths.
                dependencies = [
                    line.strip().split(" (", 1)[0] for line in report.splitlines()[1:]
                ]

                if any(not dep.startswith(("/usr/lib/", "/System/Library/")) for dep in dependencies):
                    raise RuntimeError(f"Non-system macOS dependency: {entry}\n{report}")

            # Windows system DLLs are allowed; MSYS2 and MinGW runtime DLLs are not.
            elif header.startswith(b"MZ"):
                if not system.startswith("windows_"):
                    raise RuntimeError(f"Unexpected Windows binary: {entry}")

                # Use the configured GNU or LLVM inspector to read PE architecture and DLL imports.
                report = subprocess.check_output([os.environ.get("OBJDUMP", "objdump"), "-p", str(path)], text=True)

                formats = {
                    "windows_amd64": ("pei-x86-64", "coff-x86-64"),
                    "windows_x86": ("pei-i386", "coff-i386"),
                    "windows_arm64": ("pei-aarch64-little", "pei-aarch64", "coff-arm64"),  # Accept GNU and LLVM names for ARM64 PE.
                }
                actual = re.search(r"file format (\S+)", report)

                if actual is None or actual.group(1) not in formats[system]:
                    raise RuntimeError(f"Wrong Windows architecture: {entry}")

                # Allow Windows-supplied runtime DLLs; third-party compiler runtimes must be linked statically.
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

                # Inspect every imported DLL, including API-set names used by the Windows runtime.
                dependencies = re.findall(r"DLL Name:\s*(\S+)", report)

                for dependency in dependencies:

                    name = dependency.lower()  # Windows DLL names are case-insensitive.

                    is_system_api = name.startswith(("api-ms-win-crt-", "api-ms-win-core-"))

                    if name not in allowed and not is_system_api:
                        raise RuntimeError(f"Non-system Windows dependency {dependency}: {entry}")
            else:
                continue

            # Record only recognized host binaries that passed the architecture and dependency checks.
            checked.add(path)

    # Treat an empty tool installation as a failure, not a successful zero-file verification.
    if not checked:
        raise RuntimeError("No host executables found")

    print(f"Checked {len(checked)} {system} binaries: standalone dependency policy passed.")

    return checked
