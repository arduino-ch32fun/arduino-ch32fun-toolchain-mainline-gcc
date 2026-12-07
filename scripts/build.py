#!/usr/bin/env python3
"""Prepare patched source clones and build a bare-metal RISC-V toolchain."""

import argparse
import hashlib
import json
import os
import platform
from pathlib import Path
import subprocess
import sys

# Locate inputs relative to this script so commands work from any directory.
ROOT = Path(__file__).resolve().parents[1]

COMPONENTS = ("binutils", "gcc", "picolibc")

# The matrix is the source of truth for both compiler multilibs and libc profiles.
COMPILER_MATRIX = json.loads((ROOT / "compiler_matrix.json").read_text())

# Keep only requested matrix rows and expose the arch/abi names used by the builders.
TARGETS = [
    {**row, "arch": row["march"], "abi": row["mabi"]}
    for row in COMPILER_MATRIX["profiles"]
    if row["single_thread_required"] or row["multi_thread_required"]
]


def profile_targets(profile):
    """Select the architecture/ABI entries requested for a threading profile."""

    # Reject misspelled profile names before selecting any library variants.
    if profile not in ("single", "multi"):
        raise ValueError(f"Unknown profile: {profile}")

    # Select only the architectures that need this threading model.
    return [row for row in TARGETS if row[f"{profile}_thread_required"]]


# GCC expects arch-abi-reuse-extensions entries. Empty reuse fields keep the
# requested variants explicit instead of inventing combinations outside the matrix.
MULTILIB = ";".join(f"{target['arch']}-{target['abi']}--" for target in TARGETS)

# Keep target-library size settings separate from host compiler settings.
LIBSTDCXX_OPTIONS = [
    "CXXFLAGS_FOR_TARGET=-Oz -fno-exceptions -ffunction-sections -fdata-sections",
    "--disable-libstdcxx-verbose",
]

# Use one small-libc policy for both profiles. picolibc_options() overrides
# only threading features; PICOLIBC_CFLAGS supplies the explicit -Oz codegen flag.
PICOLIBC_OPTIONS = [
    "-Dmultilib=true",
    "-Dsystem-libc=true",
    "-Dspecsdir=none",
    "-Doptimization=s",
    "-Ddebug=false",
    "-Denable-malloc=true",
    "-Dmalloc-small-bucket=0",
    "-Dformat-default=integer",
    "-Dio-c99-formats=false",
    "-Dio-long-long=false",
    "-Dio-long-double=false",
    "-Dio-pos-args=false",
    "-Dminimal-io-long-long=false",
    "-Dio-wchar=false",
    "-Dmb-capable=false",
    "-Dmb-extended-charsets=false",
    "-Dsingle-thread=true",
    "-Dthread-local-storage=false",
    "-Dthread-local-storage-api=false",
    "-Dstdio-locking=false",
    "-Datomic-ungetc=false",
    "-Dstdio-exit-flush=false",
    "-Dfast-bufio=false",
    "-Dfast-strcmp=false",
    "-Dassert-verbose=false",
    "-Dpicocrt=true",
    "-Dpicocrt-enable-mmu=false",
    "-Dsemihost=false",
    "-Dos-fallback=false",
    "-Dtests=false",
]

PICOLIBC_CFLAGS = ["-Oz", "-fno-exceptions", "-ffunction-sections", "-fdata-sections"]


def run(*args, cwd=None, env=None):
    """Log an external command and stop on failure."""

    # Show each command immediately so a long-running build has a useful live log.
    print("+", " ".join(map(str, args)), flush=True)

    try:
        # Convert Path arguments for subprocess and propagate a failed build command.
        subprocess.run(list(map(str, args)), cwd=cwd, env=env, check=True)

    except subprocess.CalledProcessError:
        # Autoconf hides the compiler's actual error in its build-directory log.

        if Path(str(args[0])).name == "configure" and cwd is not None:
            config_log = Path(cwd) / "config.log"

            if config_log.is_file():
                print(f"Configure failure details: {config_log}", flush=True)
                print(config_log.read_text(errors="replace"), flush=True)

        raise


def output(*args, cwd=None):
    """Read a tool query without adding its output to the build log."""

    # Capture a single tool query; remove its trailing newline before using the value.
    return subprocess.check_output(list(map(str, args)), cwd=cwd, text=True).strip()


def patches(component):
    """Collect patches in series order; later patches can depend on earlier ones."""

    directory = ROOT / "patches" / component
    result = []

    for line in (directory / "series").read_text().splitlines():

        # Allow comments and blank lines in the series file.
        name = line.split("#", 1)[0].strip()

        if not name:
            continue

        # Resolve links and parent components before checking that the patch stays in its directory.
        path = (directory / name).resolve()

        if not path.is_relative_to(directory.resolve()) or not path.is_file():
            raise RuntimeError(f"Invalid patch in {component}/series: {name}")

        # Retain the validated path in exactly the order declared by the maintainer.
        result.append(path)

    return result


def inputs(components=COMPONENTS):
    """Record source pins and patch hashes used to detect incompatible resumes."""

    result = {}

    for component in components:

        source = ROOT / "sources" / component

        # Fail with the appropriate restoration command instead of building an absent source tree.
        if not (source / ".git").exists():
            raise RuntimeError("Initialize sources with git submodule update --init --recursive")

        # Git records each component's exact revision as a submodule reference.
        pin = output("git", "rev-parse", f":sources/{component}", cwd=ROOT)

        # Require the actual source checkout to match the declared pin before hashing patches.
        revision = output("git", "rev-parse", "HEAD", cwd=source)

        if revision != pin:
            raise RuntimeError(f"{component}: checkout differs from the pinned revision; restore the pinned sources")

        # Record patch contents as well as names so editing a patch invalidates an old build.
        result[component] = {
            "revision": revision,
            "patches": [
                {"name": p.name, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
                for p in patches(component)
            ],
        }

    return result


def prepare(build, manifest, components=COMPONENTS):
    """Prepare patched clones without modifying the pinned source submodules."""

    stamp = build / "manifest.json"

    # An existing build may resume only with exactly the same recorded inputs.
    if stamp.exists():
        if json.loads(stamp.read_text()) != manifest:
            raise RuntimeError("Build inputs changed. Use a new --build-dir or remove the old build folder.")
    else:
        # Do not adopt an unrelated directory whose objects have unknown provenance.
        if build.exists() and any(build.iterdir()):
            raise RuntimeError("Build folder is nonempty without a manifest; use a fresh --build-dir.")

        # Create the build root and save its identity before preparing any component.
        build.mkdir(parents=True, exist_ok=True)
        stamp.write_text(json.dumps(manifest, indent=2) + "\n")

    # Completed source preparations can be reused; partial patching cannot.
    for component in components:

        # Keep patched worktrees and completion markers separate from the pinned originals.
        destination = build / "src" / component
        ready = build / f".{component}-prepared"

        # A completed component can be skipped only if its prepared checkout still exists.
        if ready.exists():
            if not (destination / ".git").exists():
                raise RuntimeError(f"Missing prepared source: {destination}")

            continue

        # Do not apply a series twice over a partially patched tree left by an interrupted run.
        if destination.exists():
            raise RuntimeError(f"Incomplete preparation at {destination}; use a fresh build folder.")

        # Create the private clone location; shared Git objects avoid duplicating the upstream history.
        destination.parent.mkdir(parents=True, exist_ok=True)

        run(
            "git",
            "clone",

            # Clones do not inherit the source repository's local Git settings.
            # Preserve upstream LF bytes for patch matching on Windows.
            "--config",
            "core.autocrlf=false",
            "--shared",
            "--no-checkout",
            ROOT / "sources" / component,
            destination,
        )

        # Check out the recorded revision, ignoring any uncommitted edits in the original worktree.
        run("git", "checkout", "--detach", manifest["sources"][component]["revision"], cwd=destination)

        # Check and apply each patch inside the private clone; a failure must prevent its ready marker.
        for patch in patches(component):

            run("git", "apply", "--check", patch, cwd=destination)
            run("git", "apply", patch, cwd=destination)

        # Stamp only after every patch succeeds.
        ready.touch()


def picolibc_options(profile="single"):
    """Keep size options identical while changing the multi-profile threading flags."""

    # Reject unknown profiles before constructing Meson options.
    if profile not in ("single", "multi"):
        raise ValueError(f"Unknown picolibc profile: {profile}")

    # Start with single-thread defaults; multi changes only locking and thread-local storage.
    overrides = {}

    if profile == "multi":
        overrides = {
            "single-thread": "false",
            "stdio-locking": "true",
            "thread-local-storage": "true",
            "thread-local-storage-api": "true",
        }

    # Replace values by option name so no contradictory Meson flags are emitted.
    options = []

    for option in PICOLIBC_OPTIONS:

        # Preserve each size setting unless this profile explicitly replaces that option.
        name, value = option[2:].split("=", 1)

        options.append(f"-D{name}={overrides.get(name, value)}")

    return options


def build_picolibc(build, jobs, env, profile="single", destination=None):
    """Build only the multilibs selected for this picolibc threading profile."""

    # Meson runs under MSYS Python with POSIX paths, even with UCRT64 host GCC.
    # Keep this environment change local to the picolibc build.
    if sys.platform == "cygwin":

        env = env.copy()
        env["MSYSTEM"] = "MSYS"

    # Give each profile its own Meson machine file while sharing the installed compiler.
    prefix = build / "install"

    cross = build / (
        "picolibc-cross.ini" if profile == "single" else "picolibc-multi-cross.ini"
    )

    # Meson must use the bootstrap target compiler, not the host compiler.
    binaries = {
        name: str(prefix / "bin" / ("riscv-none-elf-" + tool))
        for name, tool in (
            ("c", "gcc"),
            ("cpp", "g++"),
            ("ar", "ar"),
            ("as", "as"),
            ("strip", "strip"),
            ("nm", "nm"),
        )
    }

    # Libc is being built here, so compiler probes cannot link against an already
    # installed libc. Meson also skips trying to execute a RISC-V sanity binary.
    binaries["c"] = [binaries["c"], "-nostdlib"]
    binaries["cpp"] = [binaries["cpp"], "-nostdlib"]

    # Meson machine files use single-quoted strings, not JSON double quotes.
    cross.write_text("[binaries]\n" + "".join(f"{k} = {v!r}\n" for k, v in binaries.items()) + "\n[host_machine]\nsystem = 'unknown'\ncpu_family = 'riscv32'\n" "cpu = 'riscv'\nendian = 'little'\n\n[properties]\n" "skip_sanity_check = true\n\n[built-in options]\n" + f"c_args = {PICOLIBC_CFLAGS!r}\ncpp_args = {PICOLIBC_CFLAGS!r}\n")

    # Keep single and multi object directories separate so their configuration cannot mix.
    obj = build / ("obj/picolibc" if profile == "single" else "obj/picolibc-multi")

    # Configure only a new Meson build; a matching existing build resumes incrementally.
    if not (obj / "build.ninja").exists():
        # GCC canonicalizes -march; use its directory names rather than guessing.
        directories = [
            output(prefix / "bin/riscv-none-elf-gcc", f"-march={row['arch']}", f"-mabi={row['abi']}", "-print-multi-directory")
            for row in profile_targets(profile)
        ]

        # Refuse an empty selection rather than letting Meson build unintended default variants.
        if not directories:
            raise RuntimeError(f"No targets requested for {profile} profile")

        # Pass the explicit library selection, profile settings, and installation layout to Meson.
        run("meson", "setup", obj, build / "src/picolibc", "--cross-file", cross, f"--prefix={destination or prefix / 'riscv-none-elf'}", "--libdir=lib", "--includedir=include", *picolibc_options(profile), "-Dmultilib-list=" + ",".join(directories), env=env)

    # Installation reuses the completed build and must not trigger another compile.
    run("meson", "compile", "-C", obj, "-j", jobs, env=env)
    run("meson", "install", "-C", obj, "--no-rebuild", env=env)


def build_toolchain(
    build, jobs, stop_after="build", static_host=False, standalone_host=False
):
    """Build binutils, bootstrap GCC, picolibc, and finally the C++ runtime."""

    # Put this build's tools first so later stages use the assembler and compiler just installed.
    prefix = build / "install"
    env = os.environ.copy()
    env["PATH"] = str(prefix / "bin") + os.pathsep + env.get("PATH", "")
    common = [f"--prefix={prefix}", "--target=riscv-none-elf"]

    def stage(name, component, options, targets, install):
        """Resume one configured Autoconf/make stage and install its results."""

        # Separate bootstrap and final object trees even though they use the same GCC sources.
        obj = build / "obj" / name

        obj.mkdir(parents=True, exist_ok=True)

        # Reuse a configured stage only after prepare() has accepted the complete input manifest.
        if not (obj / "Makefile").exists():

            host_options = []

            if component in ("gcc", "binutils"):

                if static_host:
                    # Host static-link flags must not leak into target-library links.
                    host_options = [
                        "LDFLAGS=-static",
                        "LDFLAGS_FOR_TARGET=",
                        "--without-zstd",
                        "--disable-shared",
                    ]
                    
                elif standalone_host:
                    # macOS retains Apple system libraries, but no Homebrew runtimes.
                    host_options = [
                        "--without-zstd",
                        "--disable-shared",
                        "--with-included-gettext",
                    ]

            # GMP embeds source paths in C includes; MinGW cannot resolve /c/...
            # there. Relative configure paths keep nested source paths portable.
            run(os.path.relpath(build / "src" / component / "configure", obj), *common, *host_options, *options, cwd=obj, env=env)

        # Configure recursively invokes GCC with LDFLAGS, so keep its -static.
        # AM_LDFLAGS reaches Libtool links without poisoning configure probes:
        # -all-static includes libc as well as the static binutils libraries.
        link_flags = (
            ["AM_LDFLAGS=-all-static"] if static_host and component == "binutils" else []
        )

        # Build the requested stage with the caller's parallelism, then install it for dependent stages.
        run("make", f"-j{jobs}", *link_flags, *targets, cwd=obj, env=env)
        run("make", f"-j{jobs}", *link_flags, *install, cwd=obj, env=env)

    # The assembler and linker must exist before GCC can build libgcc.
    stage("binutils", "binutils", ["--disable-nls", "--disable-werror", "--disable-gdb", "--disable-gdbserver", "--disable-sim", "--disable-gprofng",], [], ["install"])

    # A binutils-only request ends before any compiler or target-library work.
    if stop_after == "binutils":
        return

    # GCC still uses --with-newlib for bare-metal libc conventions with picolibc.
    gcc_options = [
        "--with-arch=rv32imac",
        "--with-abi=ilp32",
        "--with-newlib",
        "--enable-multilib",
        f"--with-multilib-generator={MULTILIB}",
        "--disable-nls",
        "--disable-shared",
        "--disable-threads",
        "--disable-libssp",
        "--disable-libquadmath",
        "--disable-libgomp",
        "--disable-libatomic",
        "--disable-libstdcxx-pch",
        "--disable-analyzer",
        "--enable-checking=release",
    ]

    gcc_options.append("--with-picolibc")

    # Bootstrap GCC can build libc before target headers and libraries exist.
    stage("gcc-bootstrap", "gcc", [*gcc_options, "--enable-languages=c,c++", "--without-headers"], ["all-gcc", "all-target-libgcc"], ["install-gcc", "install-target-libgcc"])

    # The GCC-only stage supplies the bootstrap compiler and libgcc but does not build libc.
    if stop_after == "gcc":
        return

    # The final C++ runtime must use the just-installed picolibc headers.
    build_picolibc(build, jobs, env)

    # Reconfigure GCC with libc available so the final installation includes its C++ runtime.
    stage("gcc-final", "gcc", [*gcc_options, "--enable-languages=c,c++", *LIBSTDCXX_OPTIONS], [], ["install"])


def main():
    """Validate CLI inputs, record provenance, and dispatch the requested stages."""

    # Expose partial builds, profile reuse, packaging policy, and the build job limit.
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument("action", choices=("prepare", "build", "build_all", "binutils", "gcc", "profiles"), nargs="?", default="build", help="build_all builds the complete toolchain and both library profiles")
    parser.add_argument("--build-dir", type=Path, default=ROOT / "build")
    parser.add_argument("--reuse-profiles-from", type=Path, help="reuse matching target libraries with the profiles action")

    parser.add_argument("--standalone-host", action="store_true", help="package without third-party host runtimes (macOS uses system libraries)")
    parser.add_argument("--static-host", action="store_true", help="statically link Linux or MinGW host runtimes")

    parser.add_argument("--download-prerequisites", action="store_true", help="fetch checksum-verified GCC host libraries into the prepared source tree")
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 1)
    args = parser.parse_args()

    # Validate before touching any source checkout or build directory.
    if args.jobs < 1:
        parser.error("--jobs must be positive")

    # Translate standalone packaging into static linking on hosts that support it.
    host_system = platform.system()

    supports_static_host = host_system == "Linux" or host_system.startswith(("MSYS", "MINGW", "CYGWIN"))

    if args.standalone_host and supports_static_host:
        args.static_host = True

    if args.static_host and platform.system() == "Darwin":
        parser.error("use --standalone-host on macOS")

    # Resolve the requested path before rejecting locations that could overlap original sources.
    build = args.build_dir.resolve()

    if (
        build == ROOT
        or ROOT.is_relative_to(build)
        or build.is_relative_to(ROOT / "sources")
    ):
        parser.error("build directory must be separate from the repository root and source submodules")

    # Profile additions validate the existing base build in build_profiles.py.
    if args.action == "profiles":
        from build_profiles import build_profiles

        build_profiles(build, args.jobs, reuse=args.reuse_profiles_from)

        return

    # Profile reuse is meaningful only for the profile-building action.
    if args.reuse_profiles_from:
        parser.error("--reuse-profiles-from requires the profiles action")

    # Persist all inputs that make an existing object directory unsafe to reuse.
    selected = COMPONENTS

    manifest = {
        "sources": inputs(selected),
        "multilib": MULTILIB,
        "compiler_matrix": COMPILER_MATRIX,
        "libc": "picolibc",
        "static_host": args.static_host,
        "standalone_host": args.standalone_host,
        "host": {
            "system": platform.system(),
            "machine": platform.machine(),
            "environment": {
                key: os.environ.get(key)
                for key in (
                    "CC",
                    "CXX",
                    "CFLAGS",
                    "CXXFLAGS",
                    "MACOSX_DEPLOYMENT_TARGET",
                )
            },
        },
        "libc_options": picolibc_options("single"),
        "libstdcxx_options": LIBSTDCXX_OPTIONS,
        "download_prerequisites": args.download_prerequisites,
        "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "build_dir": str(build),
    }

    manifest["picolibc_cflags"] = PICOLIBC_CFLAGS

    # Partial actions prepare only their dependencies; a full build prepares all.
    components = {"binutils": ("binutils",), "gcc": ("binutils", "gcc")}.get(args.action, selected)

    prepare(build, manifest, components)

    # Fetch GCC's checked host-library prerequisites only when this action prepares GCC.
    if args.download_prerequisites and "gcc" in components:
        run("sh", "contrib/download_prerequisites", "--no-isl", cwd=build / "src/gcc")

    # Preparation alone stops after cloning and patching; other actions continue into compilation.
    if args.action != "prepare":
        stop_after = "build" if args.action == "build_all" else args.action

        build_toolchain(build, args.jobs, stop_after=stop_after, static_host=args.static_host, standalone_host=args.standalone_host)

    # The multi-profile libraries require the completed compiler and single-profile installation.
    # Only reach this stage after the base build succeeds, using the same directory and job limit.
    if args.action == "build_all":
        from build_profiles import build_profiles

        build_profiles(build, args.jobs)


# Allow imports by tests and profile builders without starting a build.
if __name__ == "__main__":
    try:
        main()
    # Report expected build failures concisely and return a failing status to CI.
    except (RuntimeError, subprocess.CalledProcessError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        sys.exit(1)
