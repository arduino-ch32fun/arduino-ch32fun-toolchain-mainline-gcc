# Mainline GCC toolchain for CH32

This repository builds and packages a `riscv-none-elf` C and C++ toolchain for WCH's CH32 and related RISC-V microcontrollers, using GCC 16.2, binutils 2.47, and picolibc 1.8.12.

The toolchain includes support for WCH's compressed instructions and fast interrupt handlers.

Source revisions are pinned, and the project's [patches](patches/Readme.md) are applied during the build.

## Release packages

Each release package contains the C and C++ compilers, assembler, linker, binary utilities, and prebuilt runtime libraries. The libraries include architecture-specific variants (multilibs) and single-threaded and multithreaded picolibc profiles where supported.

The [compiler matrix](compiler_matrix.json) lists the instruction sets, calling conventions, library profiles, and WCH devices covered by the toolchain.

Packages are produced for:

- Windows: x86 (32-bit), x64, and ARM64.
- Linux: x64 and ARM64.
- macOS: Intel x64 and Apple Silicon.

All packages are built on Linux x64 and contain tools that run on their respective platforms to compile RISC-V firmware. Packages include PlatformIO metadata, and each release archive has a SHA-256 checksum.
