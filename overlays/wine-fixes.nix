# Wine (`wine`, `wine64`, `wine-wow64`) builds both native Linux ELF host tools
# (`wineserver`, `winegcc`, `*.so` unixlibs) and cross-compiled Windows PE/COFF
# DLLs (`x86_64-w64-mingw32-gcc`, `i686-w64-mingw32-gcc`).
#
# In Cyrene's world rebuild, `elyld-ld`'s setup-hook exports
# `NIX_CFLAGS_LINK=" -B.../ld-prefix"`. Because mingw gcc-wrappers in
# `nativeBuildInputs` run at `targetOffset = 0`, `mangleVarList` copies the
# un-suffixed `NIX_CFLAGS_LINK` into `NIX_CFLAGS_LINK_x86_64_w64_mingw32` and
# `NIX_CFLAGS_LINK_i686_w64_mingw32`, passing `-B.../ld-prefix` to mingw's
# `collect2`, which then invokes 64-bit Linux ELF `elyld` instead of
# `*-w64-mingw32-ld.bfd` and fails with `Emulation 'i386pep' / 'i386pe' is
# not yet supported`.
#
# Wrap the mingw cross-compiler wrappers on PATH during Wine builds to strip
# `-B*-elyld-ld/ld-prefix` from `NIX_CFLAGS_LINK*` so PE/COFF DLLs link with
# mingw `ld.bfd`, while native Linux ELF binaries/libraries in Wine still link
# with ElyLD.
final: prev: {
  winePackagesFor =
    wineBuild:
    (prev.winePackagesFor wineBuild).extend (
      _: pkgPrev: {
        minimal = pkgPrev.minimal.overrideAttrs (old: {
          preConfigure = (old.preConfigure or "") + ''
            _mingwLdFixDir="$TMPDIR/mingw-ld-fix"
            mkdir -p "$_mingwLdFixDir"
            for _tool in \
              x86_64-w64-mingw32-gcc x86_64-w64-mingw32-g++ x86_64-w64-mingw32-cpp \
              i686-w64-mingw32-gcc i686-w64-mingw32-g++ i686-w64-mingw32-cpp; do
              if _real=$(command -v "$_tool"); then
                cat > "$_mingwLdFixDir/$_tool" <<EOF
            #!${prev.runtimeShell}
            _strip_elyld() {
              _out=""
              for _tok in \$1; do
                case "\$_tok" in
                  -B*-elyld-ld/ld-prefix) ;;
                  *) _out="\''${_out:+\$_out }\$_tok" ;;
                esac
              done
              printf '%s' "\$_out"
            }
            export NIX_CFLAGS_LINK="\$(_strip_elyld "\''${NIX_CFLAGS_LINK:-}")"
            export NIX_CFLAGS_LINK_FOR_BUILD="\$(_strip_elyld "\''${NIX_CFLAGS_LINK_FOR_BUILD:-}")"
            exec "$_real" "\$@"
            EOF
                chmod +x "$_mingwLdFixDir/$_tool"
              fi
            done
            export PATH="$_mingwLdFixDir:$PATH"
          '';
        });
      }
    );
}
