# Mainline GCC toolchain for CH32

Source-based `riscv-none-elf` toolchain  using GCC 16.2, binutils 2.47 and picolibc 1.8.12 are pinned Git submodules under `sources/`.

Patches are applied from the patches folder during build.

Current patches add support the the WCH compressed instructions and fast interrupt.

included in the release packages are pre-built multi libs cover every instruction set combination used by all existing WCH RISC-V chips (as of 2026-12-03)
