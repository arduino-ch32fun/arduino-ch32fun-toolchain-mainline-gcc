# Toolchain patches

## Binutils

### [0001-riscv-xwchc.patch](binutils/0001-riscv-xwchc.patch)

Adds support for WCH's compressed instructions.

## GCC

### [0001-riscv-xwchc.patch](gcc/0001-riscv-xwchc.patch)

Adds recognition of WCH's compressed instruction extension in GCC.

### [0002-riscv-wch-fast-interrupt.patch](gcc/0002-riscv-wch-fast-interrupt.patch)

Adds support for WCH's fast interrupt handlers.

### [0003-picolibc-riscv-multilib-check.patch](gcc/0003-picolibc-riscv-multilib-check.patch)

Prevents picolibc from silently selecting incompatible runtime libraries for unsupported processor configurations.

### [0004-libgcc-normalize-ranlib-paths.patch](gcc/0004-libgcc-normalize-ranlib-paths.patch)

Fixes Windows path-length failures when installing GCC's runtime libraries.

### [0005-libstdcxx-normalize-source-paths.patch](gcc/0005-libstdcxx-normalize-source-paths.patch)

Fixes Windows path-length failures when configuring GCC's C++ standard library.

### [0006-windows-arm64-host.patch](gcc/0006-windows-arm64-host.patch)

Adds support for building GCC to run on Windows ARM64.

### [0007-windows-manifest-direct-link.patch](gcc/0007-windows-manifest-direct-link.patch)

Keeps Windows long-path and UTF-8 support enabled when building GCC with LLVM-MinGW.

## Picolibc

### [0001-skip-disabled-semihost-crt.patch](picolibc/0001-skip-disabled-semihost-crt.patch)

Fixes build failures caused by compiling semihosting startup code when semihosting is disabled.

### [0002-fix-allocator-growth-locking.patch](picolibc/0002-fix-allocator-growth-locking.patch)

Fixes allocator locking when heap expansion returns memory at an unexpected address.

### [0003-allow-optional-buffered-stdio-locks.patch](picolibc/0003-allow-optional-buffered-stdio-locks.patch)

Allows temporary buffered streams to skip unnecessary locks.

### [0004-avoid-vdprintf-lock-allocation.patch](picolibc/0004-avoid-vdprintf-lock-allocation.patch)

Prevents temporary streams in `vdprintf()` from allocating locks that are never freed.

### [0005-make-ftrylockfile-nonblocking.patch](picolibc/0005-make-ftrylockfile-nonblocking.patch)

Makes `ftrylockfile()` nonblocking when the application supplies the new try-lock hook.

### [0006-clear-closed-stream-locks.patch](picolibc/0006-clear-closed-stream-locks.patch)

Prevents closed standard streams from retaining pointers to freed locks.
