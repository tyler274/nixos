# LARP More Better (Windows x64 runtime for Xbox Series GDK titles) run under
# Wine. Not in nixpkgs.
#
# The application is Windows-only: a Rust launcher (`larp-launcher.exe`) that
# converts the title files you supply into a local `larp.exe`, bakes texture
# packs and then renders with Direct3D 12. So this package is the release
# archive plus a wrapper that runs the launcher inside a Wine prefix.
#
# D3D12 needs a shader-model-6.6 backend. nixpkgs Wine ships libvkd3d, which is
# not enough, so the wrapper installs the Windows vkd3d-proton DLLs into the
# prefix and overrides `d3d12`/`d3d12core` to native. vkd3d-proton ignores the
# Agility SDK copy the release carries in `D3D12/`, so the pinned build here
# decides the D3D12 implementation.
#
# The launcher, the converter and the bakers all write beside the executable
# (`lmb.toml`, `packs/`, `larp.exe`, `reports/`), and the Nix store is
# read-only. Like the vodka package, the wrapper therefore copies each release
# into `${XDG_DATA_HOME:-~/.local/share}/larp-more-better/install` once per
# version and runs it from there. Set LMB_INSTALL_DIR to use another folder.
#
# Not mapped: DirectStorage. The release's `dstorage.dll` needs a Windows
# DirectStorage runtime, so texture packs load through the normal path.
# Also not mapped: the one-time NVIDIA driver shader-cache prompt, which is a
# Windows administrator registry write.
{
  lib,
  stdenvNoCC,
  fetchurl,
  unzip,
  zstd,
  writeShellScriptBin,
  makeDesktopItem,
  wine,
}:

let
  sources = lib.importJSON ./sources.json;

  vkd3dVersion = "3.2";
  vkd3d-proton-windows = stdenvNoCC.mkDerivation {
    name = "vkd3d-proton-windows-${vkd3dVersion}";
    src = fetchurl {
      url = "https://github.com/HansKristian-Work/vkd3d-proton/releases/download/v${vkd3dVersion}/vkd3d-proton-${vkd3dVersion}.tar.zst";
      hash = "sha256-SMe+x84IRtBF2XmYpmqdGjS8dkPvba51o8uB6BDQjZs=";
    };
    nativeBuildInputs = [ zstd ];
    dontUnpack = true;
    dontConfigure = true;
    dontBuild = true;
    dontFixup = true;
    installPhase = ''
      runHook preInstall
      mkdir -p "$out/share/vkd3d-proton" unpack
      tar --zstd -xf "$src" -C unpack
      install -Dm644 unpack/vkd3d-proton-${vkd3dVersion}/x64/d3d12.dll "$out/share/vkd3d-proton/d3d12.dll"
      install -Dm644 unpack/vkd3d-proton-${vkd3dVersion}/x64/d3d12core.dll "$out/share/vkd3d-proton/d3d12core.dll"
      runHook postInstall
    '';
    meta = {
      description = "vkd3d-proton Windows DLLs (d3d12, d3d12core) for a Wine prefix";
      homepage = "https://github.com/HansKristian-Work/vkd3d-proton";
      license = lib.licenses.lgpl21Plus;
      platforms = [ "x86_64-linux" ];
    };
  };

  larp-more-better-release = stdenvNoCC.mkDerivation {
    pname = "larp-more-better-release";
    inherit (sources) version;

    src = fetchurl {
      inherit (sources) url hash;
    };

    nativeBuildInputs = [ unzip ];

    dontConfigure = true;
    dontBuild = true;
    dontFixup = true;

    installPhase = ''
      runHook preInstall
      mkdir -p "$out/share/larp-more-better" unpack
      unzip -q "$src" -d unpack
      # The archive holds one top-level folder (LarpMoreBetter-<version>).
      cp -r unpack/*/. "$out/share/larp-more-better"/
      chmod -R u+w "$out/share/larp-more-better"
      for f in larp-launcher.exe tools/larp-convert.exe tools/larp_runtime.dll README.txt; do
        test -f "$out/share/larp-more-better/$f" || {
          echo "missing $f in the release archive" >&2
          exit 1
        }
      done
      runHook postInstall
    '';

    meta = {
      description = "LARP More Better: Windows x64 runtime for Xbox Series GDK titles";
      homepage = "https://github.com/larp-more-better/larp-more-better";
      license = lib.licenses.gpl3Plus;
      platforms = [ "x86_64-linux" ];
    };
  };

  desktopItem = makeDesktopItem {
    name = "larp-more-better";
    desktopName = "LARP More Better";
    exec = "larp-more-better";
    icon = "applications-games";
    categories = [ "Game" ];
    comment = "LARP More Better launcher (Wine)";
  };

  launchScript = writeShellScriptBin "larp-more-better" ''
    set -euo pipefail

    release=${lib.escapeShellArg "${larp-more-better-release}/share/larp-more-better"}
    vkd3d=${lib.escapeShellArg "${vkd3d-proton-windows}/share/vkd3d-proton"}
    version=${lib.escapeShellArg sources.version}
    data="''${XDG_DATA_HOME:-$HOME/.local/share}/larp-more-better"
    dest="''${LMB_INSTALL_DIR:-$data/install}"

    export WINEPREFIX="''${WINEPREFIX:-''${LMB_PREFIX:-$data/prefix}}"
    export WINEARCH=win64
    export WINEDEBUG="''${WINEDEBUG:--all}"
    # Use the vkd3d-proton DLLs installed below instead of Wine's own d3d12.
    export WINEDLLOVERRIDES="''${WINEDLLOVERRIDES:+$WINEDLLOVERRIDES;}d3d12,d3d12core=n,b"

    # Writable copy of the release: the launcher writes lmb.toml, packs/ and
    # the converted larp.exe beside itself.
    if [ "$(cat "$dest/.lmb-version" 2>/dev/null || true)" != "$version" ]; then
      echo "larp-more-better: creating a writable $version install in $dest" >&2
      mkdir -p "$dest"
      cp -r --no-preserve=ownership "$release"/. "$dest"/
      chmod -R u+w "$dest"
      printf '%s\n' "$version" >"$dest/.lmb-version"
    fi

    if [ ! -d "$WINEPREFIX/drive_c" ]; then
      echo "larp-more-better: creating Wine prefix $WINEPREFIX" >&2
      ${wine}/bin/wineboot --init >/dev/null 2>&1 || true
      ${wine}/bin/wineserver -w || true
    fi

    # 64-bit only: the release is x64 and the game runtime is x64.
    if [ "$(cat "$WINEPREFIX/.lmb-vkd3d" 2>/dev/null || true)" != "${vkd3dVersion}" ]; then
      install -Dm644 "$vkd3d/d3d12.dll" "$WINEPREFIX/drive_c/windows/system32/d3d12.dll"
      install -Dm644 "$vkd3d/d3d12core.dll" "$WINEPREFIX/drive_c/windows/system32/d3d12core.dll"
      printf '%s\n' "${vkd3dVersion}" >"$WINEPREFIX/.lmb-vkd3d"
    fi

    cd "$dest"
    exec ${wine}/bin/wine larp-launcher.exe "$@"
  '';

  larp-more-better = stdenvNoCC.mkDerivation {
    pname = "larp-more-better";
    inherit (sources) version;

    dontUnpack = true;
    dontConfigure = true;
    dontBuild = true;
    dontFixup = true;

    installPhase = ''
      runHook preInstall
      mkdir -p "$out/bin" "$out/share/applications"
      ln -s ${launchScript}/bin/larp-more-better "$out/bin/larp-more-better"
      cp ${desktopItem}/share/applications/*.desktop "$out/share/applications/"
      runHook postInstall
    '';

    meta = larp-more-better-release.meta // {
      mainProgram = "larp-more-better";
    };
  };

in
{
  inherit larp-more-better larp-more-better-release;
}
