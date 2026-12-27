# ViceLauncher 3 (native Rust/GpUI launcher for public GTA VI PC port projects).
# Not in nixpkgs.
#
# Packaged from the official Linux release tarball, not from source: the Rust
# workspace pins `rust-version = "1.100.1"` (rust/rust-toolchain.toml) and the
# pinned nixpkgs ships Rust 1.99.1, so `cargo` refuses the workspace as is.
#
# The launcher finds its data (Recipes/, runners.json, Data/) by walking up from
# the executable, so the payload stays together in `$out/share/vicelauncher` and
# `bin/vicelauncher` is a wrapper around it. Settings, saves and reports go to
# `~/.local/share/ViceLauncher`, and ports go to a folder you pick, so the
# read-only store path is not a problem.
#
# Not included: Steam and a Proton build (needed to run the Windows ports), the
# mingw/dxc tools that some ports build with, and the screenshot helpers
# (`grim`, `spectacle`, `scrot` or ImageMagick). The launcher installs the tools
# a port needs when you install that port.
{
  lib,
  stdenv,
  fetchurl,
  autoPatchelfHook,
  makeWrapper,
  makeDesktopItem,
  libxcb,
  libxkbcommon,
  dbus,
  vulkan-loader,
  wayland,
}:

let
  sources = lib.importJSON ./sources.json;

  payload = "$out/share/vicelauncher";

  # Loaded with dlopen at run time (Vulkan renderer, Wayland backend), so the
  # ELF header does not name them and autoPatchelfHook cannot add them.
  runtimeLibs = lib.makeLibraryPath [
    vulkan-loader
    wayland
  ];

  desktopItem = makeDesktopItem {
    name = "vicelauncher";
    desktopName = "ViceLauncher";
    genericName = "GTA VI port launcher";
    comment = "Install and run the public GTA VI PC port projects";
    exec = "vicelauncher";
    icon = "io.github.luckyhead11.ViceLauncher";
    categories = [ "Game" ];
    keywords = [
      "GTA"
      "Proton"
      "Wine"
      "launcher"
    ];
  };
in
stdenv.mkDerivation {
  pname = "vicelauncher";
  inherit (sources) version;

  src = fetchurl {
    inherit (sources) url hash;
  };

  nativeBuildInputs = [
    autoPatchelfHook
    makeWrapper
  ];

  buildInputs = [
    libxcb
    libxkbcommon
    dbus
    stdenv.cc.cc.lib
  ];

  dontConfigure = true;
  dontBuild = true;

  installPhase = ''
    runHook preInstall
    mkdir -p ${payload} "$out/bin"
    # The archive holds one top-level folder (ViceLauncher-<version>-linux-x86_64).
    cp -r ./. ${payload}/
    chmod -R u+w ${payload}
    chmod +x ${payload}/vicelauncher
    for f in vicelauncher Recipes runners.json Data game-builds.json; do
      test -e "${payload}/$f" || {
        echo "missing $f in the release archive" >&2
        exit 1
      }
    done
    makeWrapper ${payload}/vicelauncher "$out/bin/vicelauncher" \
      --prefix LD_LIBRARY_PATH : ${runtimeLibs}
    install -Dm644 ${payload}/logo.png \
      "$out/share/icons/hicolor/256x256/apps/io.github.luckyhead11.ViceLauncher.png"
    install -Dm644 ${desktopItem}/share/applications/*.desktop \
      "$out/share/applications/io.github.luckyhead11.ViceLauncher.desktop"
    runHook postInstall
  '';

  meta = {
    description = "ViceLauncher: launcher for public GTA VI PC port projects";
    homepage = "https://github.com/LuckyHead11/ViceLauncher";
    license = lib.licenses.asl20;
    sourceProvenance = [ lib.sourceTypes.binaryNativeCode ];
    platforms = [ "x86_64-linux" ];
    mainProgram = "vicelauncher";
  };
}
