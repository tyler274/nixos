# ViceLauncher 3 (native Rust/GpUI launcher for public GTA VI PC port projects).
# Not in nixpkgs.
#
# Packaged from the official Linux release tarball (3.1.0), not from source:
# the Rust workspace pins `rust-version = "1.100.1"` (rust/rust-toolchain.toml)
# and the pinned nixpkgs ships Rust 1.99.1, so `cargo` refuses the workspace as
# is. The unpacked payload lives in `vicelauncher-release`
# (`$out/share/vicelauncher`) because the launcher walks up from its executable
# to locate Recipes/, runners.json, Data/, and game-builds.json.
#
# Wrapped in a multi-arch `buildFHSEnv` (`multiArch = true`,
# `includeClosures = true`, `privateTmp = false`) mirroring `pkgs.steam`'s FHS
# runtime so Steam Linux Runtime (`SteamLinuxRuntime_sniper` /
# `pressure-vessel-wrap` / `bwrap`) has `/bin/true`, `/usr/bin/*`,
# `/etc/localtime`, and 32/64-bit Vulkan/OpenGL/Wayland/X11/audio libraries,
# without leaking `LD_LIBRARY_PATH` or `/etc/ld-nix.so.preload` into child
# processes.
#
# Also supplies `/bin/ps` (`procps`), `/usr/include/vulkan/vulkan.h`
# (`vulkan-headers`), and all Linux port-setup/build tools and `pkg-config`
# `.dev` packages checked by `install.rs` (`ensure_linux_tools`,
# `ensure_linux_pkgconfig`, `linux_tool_package`, `linux_pkg_package`), because
# ViceLauncher cannot invoke a distro package manager on NixOS.
#
# `vicelauncher-fhs` exposes the same FHS environment with a bash shell for
# troubleshooting.
{
  lib,
  stdenvNoCC,
  fetchurl,
  buildFHSEnv,
  makeDesktopItem,
  runCommand,
  llvmPackages,
  pkgsCross,
}:

let
  sources = lib.importJSON ./sources.json;
  mingw = pkgsCross.mingw-msvcrt-x86_64;

  vicelauncher-release = stdenvNoCC.mkDerivation {
    pname = "vicelauncher-release";
    inherit (sources) version;

    src = fetchurl {
      inherit (sources) url hash;
    };

    dontConfigure = true;
    dontBuild = true;
    dontFixup = true;

    installPhase = ''
      runHook preInstall
      mkdir -p "$out/share/vicelauncher"
      # The archive holds one top-level folder (ViceLauncher-<version>-linux-x86_64).
      cp -r ./. "$out/share/vicelauncher/"
      chmod -R u+w "$out/share/vicelauncher"
      chmod +x "$out/share/vicelauncher/vicelauncher"
      for f in vicelauncher Recipes runners.json Data game-builds.json logo.png; do
        test -e "$out/share/vicelauncher/$f" || {
          echo "missing $f in the release archive" >&2
          exit 1
        }
      done
      runHook postInstall
    '';

    meta = {
      description = "ViceLauncher: launcher for public GTA VI PC port projects";
      homepage = "https://github.com/LuckyHead11/ViceLauncher";
      license = lib.licenses.asl20;
      sourceProvenance = [ lib.sourceTypes.binaryNativeCode ];
      platforms = [ "x86_64-linux" ];
    };
  };

  # Symlink only the MSVC-flavoured LLVM drivers cargo-xwin needs so unwrapped
  # clang does not shadow gcc in the FHS PATH.
  msvcTools = runCommand "vicelauncher-msvc-tools" { } ''
    mkdir -p $out/bin
    ln -s ${llvmPackages.clang-unwrapped}/bin/clang-cl $out/bin/clang-cl
    ln -s ${llvmPackages.llvm}/bin/llvm-lib $out/bin/llvm-lib
    ln -s ${llvmPackages.lld}/bin/lld-link $out/bin/lld-link
  '';

  targetPkgs =
    pkgs: with pkgs; [
      # Steam/SLR FHS tools (mirrors nixpkgs pkgs/by-name/st/steam/package.nix)
      bashInteractive
      coreutils
      file
      lsb-release
      pciutils
      glibc_multi.bin
      usbutils
      xdg-utils
      xz
      libcap
      libxtst
      libvdpau
      procps
      util-linux
      which
      curl
      gnutar
      gzip
      unzip
      dejavu_fonts
      (runCommand "xorg-locale" { } ''
        mkdir -p $out
        ln -s ${libx11}/share $out/share
      '')

      # Desktop, gaming, and runtime helpers
      libnotify
      bluez
      umu-launcher
      mangohud
      cabextract
      libarchive
      vulkan-tools
      wineWow64Packages.staging

      # Port build and setup toolchain
      git
      gcc
      rustup
      cargo-xwin
      msvcTools
      mingw.stdenv.cc
      glslang
      directx-shader-compiler
      pkg-config
      ninja
      gnumake
      cmake
      meson
      flex
      bison
      python3
      patch
      perl

      # Dev headers & pkg-config .pc files (explicit .dev outputs avoid
      # 32-bit/64-bit header conflicts)
      glibc_multi.dev
      vulkan-headers
      libdrm.dev
      libxcb.dev
      libx11.dev
      libxshmfence.dev
      libxrandr.dev
      wayland.dev
      wayland-protocols
      xorgproto
      libxau.dev
      libxdmcp.dev
      libxext.dev
      libxrender.dev
      libffi.dev
    ];

  multiPkgs =
    pkgs: with pkgs; [
      # Steam/SLR + GPUI + audio 64-bit & 32-bit runtime libraries
      glibc
      libxcrypt
      libGL
      libdrm
      libgbm
      udev
      libudev0-shim
      libva
      vulkan-loader
      wayland
      libxcb
      libx11
      libxkbcommon
      dbus
      fontconfig
      freetype
      zlib
      openssl
      libpulseaudio
      alsa-lib
      pipewire
    ];

  profile = ''
    # Keep Steam/pressure-vessel GTK and SDL happy inside FHS (matches nixpkgs steam/package.nix)
    unset GIO_EXTRA_MODULES
    export SDL_JOYSTICK_DISABLE_UDEV=1
    export LIBGL_DRIVERS_PATH=/run/opengl-driver/lib/dri:/run/opengl-driver-32/lib/dri
    export __EGL_VENDOR_LIBRARY_DIRS=/run/opengl-driver/share/glvnd/egl_vendor.d:/run/opengl-driver-32/share/glvnd/egl_vendor.d
    export LIBVA_DRIVERS_PATH=/run/opengl-driver/lib/dri:/run/opengl-driver-32/lib/dri
    export VDPAU_DRIVER_PATH=/run/opengl-driver/lib/vdpau:/run/opengl-driver-32/lib/vdpau

    # Redirect /etc/localtime into /usr/share/zoneinfo so pressure-vessel accepts it
    if tz="$(readlink -f /etc/localtime 2>/dev/null | grep -P -o '(?<=/zoneinfo/).*$')" && [ -n "$tz" ] && [ -e "/usr/share/zoneinfo/$tz" ]; then
      ln -sf "/usr/share/zoneinfo/$tz" /etc/localtime
    fi

    # Include /usr/share/pkgconfig for arch-independent .pc files (wayland-protocols, xorgproto)
    export PKG_CONFIG_PATH="/usr/lib/pkgconfig:/usr/share/pkgconfig''${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"

    # Supply nixpkgs' mcfgthreads headers and import/static lib to the
    # mcf-threaded MinGW cross-compiler without mixing Windows files into
    # Linux /usr/include or /usr/lib.
    export NIX_CFLAGS_COMPILE_x86_64_w64_mingw32="-idirafter ${mingw.windows.mcfgthreads.dev}/include''${NIX_CFLAGS_COMPILE_x86_64_w64_mingw32:+ $NIX_CFLAGS_COMPILE_x86_64_w64_mingw32}"
    export NIX_LDFLAGS_x86_64_w64_mingw32="-L${mingw.windows.mcfgthreads}/lib''${NIX_LDFLAGS_x86_64_w64_mingw32:+ $NIX_LDFLAGS_x86_64_w64_mingw32}"

    # Let pressure-vessel see Nix-store compatibility tools (e.g. proton-ge-bin) if selected
    export PRESSURE_VESSEL_FILESYSTEMS_RO="''${PRESSURE_VESSEL_FILESYSTEMS_RO:+$PRESSURE_VESSEL_FILESYSTEMS_RO:}/nix/store"
  '';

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

  vicelauncher = buildFHSEnv {
    pname = "vicelauncher";
    inherit (sources) version;
    multiArch = true;
    includeClosures = true;
    privateTmp = false;
    inherit targetPkgs multiPkgs profile;
    runScript = "${vicelauncher-release}/share/vicelauncher/vicelauncher";
    extraInstallCommands = ''
      install -Dm644 ${vicelauncher-release}/share/vicelauncher/logo.png \
        "$out/share/icons/hicolor/256x256/apps/io.github.luckyhead11.ViceLauncher.png"
      install -Dm644 ${desktopItem}/share/applications/*.desktop \
        "$out/share/applications/io.github.luckyhead11.ViceLauncher.desktop"
    '';
    meta = vicelauncher-release.meta // {
      mainProgram = "vicelauncher";
    };
  };

  vicelauncher-fhs = buildFHSEnv {
    name = "vicelauncher-fhs";
    multiArch = true;
    includeClosures = true;
    privateTmp = false;
    inherit targetPkgs multiPkgs profile;
    runScript = "bash";
    meta = vicelauncher-release.meta // {
      mainProgram = "vicelauncher-fhs";
    };
  };
in
{
  inherit vicelauncher vicelauncher-fhs vicelauncher-release;
}
