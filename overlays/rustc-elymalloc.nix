# Cyrene rustc: ElyMalloc as Rust's default `std::alloc` allocator.
#
# Copy `elymalloc-core` into rustc's `library/` as an rlib dep of `std` and
# wire `library/std/src/alloc.rs::__default_lib_allocator` directly to
# `elymalloc_core::ElyMalloc` (no `DT_NEEDED`, no `compiler_builtins` /
# `rust_eh_personality` duplication from whole-archiving a staticlib).
#
# Do NOT inject `extern "C" fn malloc/calloc/realloc/free/...` into `libstd`:
# every Rust `cdylib`/`staticlib` would then export those C allocator symbols
# in `.dynsym` (breaking e.g. `rpm-sequoia` symbol audits) or hide them as
# private `LOCAL` symbols under version scripts (e.g. `librsvg`, `libclamav`),
# creating split-heap hazards against glibc/preloaded C allocations. Process-
# wide C/C++ allocation on Cyrene is handled cleanly by `/etc/ld-nix.so.preload`
# (`libmimalloc.so.3`).
#
# `--set=rust.jemalloc=false` so jemalloc-sys does not also override malloc.
inputs: final: prev:
let
  inherit (prev) lib;
  # This overlay is applied to every package set, including rustc's
  # wasm32-wasip1 targetPackages. `overrideAttrs` on that rustc forces
  # `configureFlags` → wasm clang-wrapper → wasilibc → wasm-tools →
  # wasm rustc (Home Manager hits this via Firefox native-messaging-hosts).
  # Only wrap the native Linux rustc Cyrene actually runs.
  nativeLinux =
    (prev.stdenv.buildPlatform.system or "") == (prev.stdenv.hostPlatform.system or "")
    && (prev.stdenv.hostPlatform.system or "") == (prev.stdenv.targetPlatform.system or "")
    && (prev.stdenv.hostPlatform.isLinux or false);
in
if !nativeLinux then
  { }
else
  let
    elymallocCore = "${inputs.elymalloc}/rust/crates/elymalloc-core";
    patchRustcUnwrapped =
      drv:
      drv.overrideAttrs (old: {
        configureFlags = (old.configureFlags or [ ]) ++ [ "--set=rust.jemalloc=false" ];
        postPatch =
          (old.postPatch or "")
          + ''
            cp -a ${lib.escapeShellArg elymallocCore} library/elymalloc-core
            chmod -R u+w library/elymalloc-core
            rm -rf library/elymalloc-core/tests
            python3 - <<'PY'
            import re
            import textwrap
            from pathlib import Path

            cargo = Path("library/std/Cargo.toml")
            text = cargo.read_text()
            m_libc = re.search(r'libc\s*=\s*\{\s*version\s*=\s*"([^"]+)"', text)
            if not m_libc:
                raise SystemExit("std Cargo.toml: missing libc version")
            libc_ver = m_libc.group(1)

            Path("library/elymalloc-core/Cargo.toml").write_text(textwrap.dedent(f"""\
                [package]
                name = "elymalloc-core"
                version = "0.0.0"
                edition = "2021"
                license = "MIT"
                publish = false

                [features]
                debug-fill = []

                [lib]
                name = "elymalloc_core"
                test = false
                bench = false
                doctest = false

                [dependencies]
                core = {{ path = "../rustc-std-workspace-core", package = "rustc-std-workspace-core" }}

                [target.'cfg(unix)'.dependencies]
                libc = {{ version = "{libc_ver}", default-features = false, features = ["rustc-dep-of-std"] }}

                [lints.rust]
                unexpected_cfgs = {{ level = "warn", check-cfg = ['cfg(kani)'] }}
            """))

            extra = textwrap.dedent("""
                [target.'cfg(unix)'.dependencies.elymalloc-core]
                path = "../elymalloc-core"
            """)
            if "elymalloc-core" not in text:
                cargo.write_text(text + extra)

            lock_path = Path("library/Cargo.lock")
            if lock_path.exists():
                lock_text = lock_path.read_text()
                if 'name = "elymalloc-core"' not in lock_text:
                    std_pat = 'name = "std"\nversion = "0.0.0"\ndependencies = [\n'
                    if std_pat not in lock_text:
                        raise SystemExit("library/Cargo.lock: missing std package entry")
                    # Insert elymalloc-core in alphabetical order inside std's dependencies.
                    idx = lock_text.index(std_pat) + len(std_pat)
                    end = lock_text.index("]\n", idx)
                    deps = lock_text[idx:end].splitlines(keepends=True)
                    if ' "elymalloc-core",\n' not in deps:
                        deps.append(' "elymalloc-core",\n')
                        deps.sort()
                    lock_text = lock_text[:idx] + "".join(deps) + lock_text[end:]
                    pkg_block = textwrap.dedent("""\
                        [[package]]
                        name = "elymalloc-core"
                        version = "0.0.0"
                        dependencies = [
                         "libc",
                         "rustc-std-workspace-core",
                        ]
                    """)
                    # Insert [[package]] in alphabetical order so cargo --locked stays byte-exact.
                    insert_pos = len(lock_text)
                    for m_pkg in re.finditer(r'^\[\[package\]\]\nname = "([^"]+)"', lock_text, re.M):
                        if m_pkg.group(1) > "elymalloc-core":
                            insert_pos = m_pkg.start()
                            break
                    if insert_pos == len(lock_text):
                        lock_path.write_text(lock_text.rstrip() + "\n\n" + pkg_block)
                    else:
                        lock_path.write_text(lock_text[:insert_pos] + pkg_block + "\n" + lock_text[insert_pos:])

            alloc = Path("library/std/src/alloc.rs")
            a = alloc.read_text()
            marker = "pub mod __default_lib_allocator"
            idx = a.find(marker)
            if idx < 0:
                raise SystemExit("std alloc.rs: missing __default_lib_allocator")
            head, tail = a[:idx], a[idx:]
            old_use = "    use super::{GlobalAlloc, Layout, System};"
            new_imp_line = "    use crate::sys::alloc as imp;"
            if old_use in tail:
                new_use = textwrap.indent(textwrap.dedent("""\
                    use super::{GlobalAlloc, Layout, System};
                    #[cfg(unix)]
                    use elymalloc_core::ElyMalloc as DefaultAlloc;
                    #[cfg(not(unix))]
                    use super::System as DefaultAlloc;"""), "    ")
                tail = tail.replace(old_use, new_use, 1)
                tail = tail.replace("System.alloc(", "DefaultAlloc.alloc(")
                tail = tail.replace("System.dealloc(", "DefaultAlloc.dealloc(")
                tail = tail.replace("System.realloc(", "DefaultAlloc.realloc(")
                tail = tail.replace("System.alloc_zeroed(", "DefaultAlloc.alloc_zeroed(")
            elif new_imp_line in tail:
                # rustc 1.99+ calls crate::sys::alloc directly from __default_lib_allocator.
                new_imp = textwrap.indent(textwrap.dedent("""\
                    #[cfg(unix)]
                    mod imp {
                        use super::Layout;
                        use core::alloc::GlobalAlloc;
                        use elymalloc_core::ElyMalloc;

                        #[inline]
                        pub unsafe fn alloc(layout: Layout) -> *mut u8 {
                            unsafe { ElyMalloc.alloc(layout) }
                        }
                        #[inline]
                        pub unsafe fn dealloc(ptr: *mut u8, layout: Layout) {
                            unsafe { ElyMalloc.dealloc(ptr, layout) }
                        }
                        #[inline]
                        pub unsafe fn realloc(ptr: *mut u8, layout: Layout, new_size: usize) -> *mut u8 {
                            unsafe { ElyMalloc.realloc(ptr, layout, new_size) }
                        }
                        #[inline]
                        pub unsafe fn alloc_zeroed(layout: Layout) -> *mut u8 {
                            unsafe { ElyMalloc.alloc_zeroed(layout) }
                        }
                    }
                    #[cfg(not(unix))]
                    use crate::sys::alloc as imp;"""), "    ")
                tail = tail.replace(new_imp_line, new_imp, 1)
            else:
                raise SystemExit("std alloc.rs: missing __default_lib_allocator use/imp")
            alloc.write_text(head + tail)
            PY
          '';
      });

    # Patch `rustc-unwrapped` inside the `rust_1_*` `packages.stable` scope so
    # `rustc`, `clippy`, `rustfmt`, `cargo`, `cargo-auditable-cargo-wrapper`,
    # and `rustPlatform` all share one ABI-consistent ElyMalloc `rustc` (no
    # duplicate vanilla `rustc` build and no `clippy-driver` vs `rustc`
    # `librustc_driver` / `libstd` symbol mismatch in `cargo clippy`).
    patchRust =
      rustSet:
      rustSet
      // {
        packages = rustSet.packages // {
          stable = rustSet.packages.stable.overrideScope (
            _rfinal: rprev: {
              rustc-unwrapped = patchRustcUnwrapped rprev.rustc-unwrapped;
            }
          );
        };
      };
  in
  lib.optionalAttrs (prev ? rust_1_99) {
    rust_1_99 = patchRust prev.rust_1_99;
  }
  // lib.optionalAttrs (prev ? rust_1_100) {
    rust_1_100 = patchRust prev.rust_1_100;
  }
  // lib.optionalAttrs (!(prev ? rust_1_99) && !(prev ? rust_1_100)) {
    rust = patchRust prev.rust;
    rustPackages = final.rust.packages.stable;
  }
