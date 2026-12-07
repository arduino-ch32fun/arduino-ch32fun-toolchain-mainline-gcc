"""Add multithreaded libraries to an existing single-profile picolibc toolchain."""

import hashlib
import json
import os
import shlex
import shutil
import tempfile

import build as builder


def build_profiles(build, jobs, reuse=None):
    """Add multi-profile libraries by building them or reusing a verified set."""

    # Validate the installed base before writing a profile manifest or copying files.
    prefix = build / "install"
    compiler = prefix / "bin/riscv-none-elf-gcc"

    # Accept the native Windows executable suffix when locating the installed compiler.
    if compiler.with_suffix(".exe").is_file():
        compiler = compiler.with_suffix(".exe")

    # Read the base build identity and compare it with the current source and library policy.
    base_path = build / "manifest.json"
    base = json.loads(base_path.read_text())
    sources = builder.inputs(("binutils", "gcc", "picolibc"))

    if (
        base.get("libc") != "picolibc"
        or base["sources"] != sources
        or base["multilib"] != builder.MULTILIB
        or base.get("compiler_matrix") != builder.COMPILER_MATRIX
        or base["libc_options"] != builder.picolibc_options("single")
        or base["libstdcxx_options"] != builder.LIBSTDCXX_OPTIONS
    ):
        raise RuntimeError("profiles requires a matching single-profile picolibc base build")

    # Require both the compiler and completed C++ runtime; a manifest alone does not mean the build finished.
    if (
        not compiler.is_file()
        or not (prefix / "riscv-none-elf/lib/libstdc++.a").is_file()
    ):
        raise RuntimeError("Finish the single-profile picolibc build before adding profiles")

    # A matching manifest alone is insufficient if prepared sources were altered.
    for component in ("gcc", "picolibc"):

        # Check the private patched source trees that will actually be used for the extra profile.
        prepared = build / "src" / component

        if (
            builder.output("git", "rev-parse", "HEAD", cwd=prepared)
            != sources[component]["revision"]
        ):
            raise RuntimeError(f"Prepared {component} source revision differs")

        series = builder.patches(component)

        if series:
            # Later patches can change earlier patches' context. Undo them in
            # reverse order in a disposable index so each check sees the right state.
            # The prepared sources and their real Git index remain untouched.
            with tempfile.TemporaryDirectory(prefix="profile-patch-check-") as temporary:

                check_env = os.environ.copy()
                check_env["GIT_INDEX_FILE"] = os.path.join(temporary, "index")

                # Ask Git which files the series touches, including newly added
                # files that are not tracked in the original source revision.
                statistics = builder.output("git", "apply", "--numstat", "-z", *series, cwd=prepared)
                paths = sorted({entry.split("\t", 2)[2] for entry in statistics.split("\0") if entry})

                # Snapshot those working files, including changes made during
                # compilation. Avoid indexing unrelated generated build files.
                builder.run("git", "read-tree", "HEAD", cwd=prepared, env=check_env)
                builder.run("git", "add", "--force", "--all", "--", *paths, cwd=prepared, env=check_env)

                for patch in reversed(series):
                    # Apply each reversal to the temporary index so overlapping
                    # patches are checked sequentially. Accept generated CRLF files.
                    builder.run("git", "apply", "--cached", "--reverse", "--ignore-space-change", patch, cwd=prepared, env=check_env)

    # Profile settings and script hashes participate in resume compatibility.
    manifest = {
        "base_manifest_sha256": hashlib.sha256(base_path.read_bytes()).hexdigest(),
        "sources": sources,
        "multilib": builder.MULTILIB,
        "compiler_matrix": builder.COMPILER_MATRIX,
        "profiles": {
            "single": builder.picolibc_options("single"),
            "multi": builder.picolibc_options("multi"),
        },
        "cflags": builder.PICOLIBC_CFLAGS,
        "libstdcxx_options": builder.LIBSTDCXX_OPTIONS,
        "scripts": {
            name: hashlib.sha256((builder.ROOT / "scripts" / name).read_bytes()).hexdigest()
            for name in ("build.py", "build_profiles.py", "profile_driver.py")
        },
    }

    # Reuse is permitted only when the source build has matching target inputs.
    if reuse is not None:
        # Load both manifests from the proposed donor build before accepting any of its files.
        reuse = reuse.resolve()
        previous_path = reuse / "profiles-manifest.json"
        previous = json.loads(previous_path.read_text())
        previous_base_path = reuse / "manifest.json"
        previous_base = json.loads(previous_base_path.read_text())

        # Confirm the donor profile manifest still refers to its unchanged base build.
        if (
            previous["base_manifest_sha256"]
            != hashlib.sha256(previous_base_path.read_bytes()).hexdigest()
        ):
            raise RuntimeError("Reuse source base manifest changed")

        # Compare target-affecting settings while allowing the donor host platform to differ.
        for key in (
            "sources",
            "multilib",
            "compiler_matrix",
            "profiles",
            "cflags",
            "libstdcxx_options",
        ):
            if previous[key] != manifest[key]:
                raise RuntimeError(f"Reuse source differs in {key}")

        # Do not reuse target libraries from a different C-library implementation.
        if previous_base.get("libc") != "picolibc":
            raise RuntimeError("Reuse source is not picolibc")

        # Record the donor path and hashes so the copied libraries remain traceable.
        manifest["reused_profiles"] = {
            "build_dir": str(reuse),
            "manifest_sha256": hashlib.sha256(previous_path.read_bytes()).hexdigest(),
            "base_manifest_sha256": previous["base_manifest_sha256"],
        }

    # Freeze inputs before starting work so interrupted runs can resume safely.
    stamp = build / "profiles-manifest.json"

    if stamp.exists() and json.loads(stamp.read_text()) != manifest:
        raise RuntimeError("Profile inputs changed; remove only the multi-profile objects/install and profile manifest before rebuilding")

    # Persist the accepted profile identity before either copying or compiling libraries.
    stamp.write_text(json.dumps(manifest, indent=2) + "\n")

    # Share host executables and libgcc with the base installation. Only the
    # profile-dependent C/C++ headers and runtime libraries go under this root.
    destination = prefix / "riscv-none-elf/picolibc/multi"

    env = os.environ.copy()
    env["PATH"] = str(prefix / "bin") + os.pathsep + env.get("PATH", "")

    if reuse is not None:
        # Locate the donor profile and query the recipient compiler for its C++ header version.
        origin = reuse / "install/riscv-none-elf/picolibc/multi"
        version = builder.output(compiler, "-dumpversion")

        # Check every required library and per-ABI C++ header before copying.
        for target in builder.profile_targets("multi"):

            multilib = builder.output(compiler, f"-march={target['arch']}", f"-mabi={target['abi']}", "-print-multi-directory")

            for name in ("libc.a", "libm.a", "libstdc++.a", "libsupc++.a", "crt0.o"):
                if not (origin / "lib" / multilib / name).is_file():
                    raise RuntimeError(f"Missing reused library: {multilib}/{name}")

            if not (origin / "include/c++" / version / "riscv-none-elf" / multilib / "bits/c++config.h").is_file():
                raise RuntimeError(f"Missing reused C++ headers: {multilib}")

        # Merge the validated donor profile while preserving its library and header symlinks.
        shutil.copytree(origin, destination, symlinks=True, dirs_exist_ok=True)

        # Record a content inventory so reuse is reviewable and verifiable.
        inventory = {}

        for path in sorted(destination.rglob("*")):

            # Use relative inventory names so the record remains useful after relocation.
            name = str(path.relative_to(destination))

            # Record link targets separately; a symlink identity is not the same as its target's bytes.
            if path.is_symlink():
                inventory[name] = {"symlink": os.readlink(path)}
            elif path.is_file():
                inventory[name] = {
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest()
                }

        (build / "reused-profile-files.json").write_text(json.dumps(inventory, indent=2) + "\n")
        
    else:
        # Build libc first: each C++ variant must compile against its multi headers.
        builder.build_picolibc(build, jobs, env, "multi", destination)
        version = builder.output(compiler, "-dumpversion")

        for target in builder.profile_targets("multi"):

            # Ask GCC where this architecture/ABI belongs and give that variant a separate object tree.
            arch, abi = target["arch"], target["abi"]
            flags = [f"-march={arch}", f"-mabi={abi}"]
            multilib = builder.output(compiler, *flags, "-print-multi-directory")
            obj = build / "obj/libstdc++-multi" / multilib

            obj.mkdir(parents=True, exist_ok=True)

            # Select the target ABI and profile paths explicitly for this configure.
            target_env = env.copy()

            common = [
                *flags,
                "-B" + str(destination / "lib") + "/",
                "-isystem",
                str(destination / "include"),
            ]

            # Bind both language drivers to the selected ABI and multi-profile headers and libraries.
            for variable, tool in (("CC", "gcc"), ("CXX", "g++")):
                target_env[variable] = shlex.join([str(prefix / ("bin/riscv-none-elf-" + tool)), *common])

            # Use the same installed RISC-V tools for archive creation and symbol inspection.
            for variable, tool in (
                ("AR", "ar"),
                ("RANLIB", "ranlib"),
                ("AS", "as"),
                ("NM", "nm"),
            ):
                target_env[variable] = str(prefix / ("bin/riscv-none-elf-" + tool))

            # Apply the shared small-library optimization policy to both C and C++ sources.
            target_env["CFLAGS"] = " ".join(builder.PICOLIBC_CFLAGS)
            target_env["CXXFLAGS"] = " ".join(builder.PICOLIBC_CFLAGS)

            # Configure one ABI at a time. The outer loop selects multilibs, so
            # libstdc++ must not recursively generate a second multilib matrix.
            if not (obj / "Makefile").exists():
                builder.run(os.path.relpath(build / "src/gcc/libstdc++-v3/configure", obj), "--host=riscv-none-elf", "--target=riscv-none-elf", f"--prefix={destination}", f"--libdir={destination / 'lib'}", f"--with-gxx-include-dir={destination / 'include/c++' / version}", "--disable-multilib", "--with-target-subdir=riscv-none-elf", "--with-newlib", "--with-picolibc", "--disable-shared", "--disable-threads", "--disable-nls", "--disable-libstdcxx-pch", "--disable-libstdcxx-verbose", cwd=obj, env=target_env)

            # Compile this variant and install its runtime archives before installing its header sets.
            builder.run("make", f"-j{jobs}", cwd=obj, env=target_env)
            builder.run("make", f"-j{jobs}", "install-exec", cwd=obj, env=target_env)

            # libstdc++ clears MAKEOVERRIDES in recursive makes. Install headers
            # directly so each target's configuration keeps its multilib directory.
            builder.run("make", f"-j{jobs}", "install-headers", f"MULTISUBDIR={'' if multilib == '.' else '/' + multilib}", cwd=obj / "include", env=target_env)

            # Core C++ headers (compare, new, exception, and others) are installed
            # separately by libsupc++; install-exec above only installs libraries.
            builder.run("make", f"-j{jobs}", "install-data", f"MULTISUBDIR={'' if multilib == '.' else '/' + multilib}", cwd=obj / "libsupc++", env=target_env)

    # Standalone releases use direct caller flags and must not require Python.
    if not (base.get("static_host") or base.get("standalone_host")):
        # Development installs get convenience launchers; standalone packages use direct compiler flags.
        driver = prefix / "bin/picolibc-profile-driver.py"

        shutil.copy2(builder.ROOT / "scripts/profile_driver.py", driver)
        driver.chmod(0o755)

        for tool in ("gcc", "g++"):

            # Give each language its own launcher name so the shared script can choose gcc or g++.
            alias = prefix / ("bin/riscv-none-elf-" + tool + "-multi")

            alias.unlink(missing_ok=True)
            alias.symlink_to(driver.name)

    # Report completion only after every requested profile and optional launcher is installed.
    print("Single and multi profiles installed with one shared compiler/binutils set.", flush=True)
