# VODKA (Xbox Series compatibility layer launcher) from the official Linux
# release tarball (git.gtahub.st/github/git.vodka.build--skuza--vodka).
#
# The native Tauri launcher hardcodes /bin/bash, /usr/bin/realpath, and
# /usr/bin/xdg-open (plus optional /usr/bin/nvidia-smi), so we run it inside
# buildFHSEnv rather than using autoPatchelfHook. GE-Proton is supplied from
# nixpkgs via PROTONPATH (using only the .steamcompattool output).
#
# Because linux/setup.sh --install-compiler tries to write into the directory
# beside vodka.exe (read-only in the Nix store), withShaderCompiler ? false
# fetches and verifies Microsoft's Windows SDK d3dcompiler_47.dll at build
# time instead. That DLL is redistributed under Microsoft Windows SDK license
# terms; set withShaderCompiler = false to opt out and supply it in the
# Proton prefix yourself.
#
# The launcher treats the directory that holds `vodka-launcher` as its
# installation root. That root must be writable: 0.9.0 locks it with
# `.vodka-install.lock` and installs runtime components (SDL3, Agility SDK,
# DLSS) as files beside `vodka.exe`. A read-only Nix store path therefore fails
# with "Cannot open the installation lock". The wrapper copies the release into
# `${XDG_DATA_HOME:-~/.local/share}/vodka/install` once per version and runs the
# launcher from there. Set VODKA_INSTALL_DIR to use another folder.
#
# The launcher would download its runtime DLLs (SDL3, DLSS, FSR, Streamline,
# MFG-Unlocker) from vendor URLs on first run. That set is instead fetched here
# with fixed hashes (runtimes.json) and copied into the install directory, so
# the launcher shows every component as verified and needs no network. Block
# the launcher's network anyway (see the OpenSnitch rule in
# modules/nixos/desktop-common.nix); a hijacked release URL cannot change
# content that Nix checks against a pinned hash.
#
# `vodka-fhs` exposes the same FHS environment with a bash shell, used to run
# local dev builds (launcher/src-tauri/target/release/larp-launcher) and for
# debugging.
{
  lib,
  stdenvNoCC,
  fetchurl,
  buildFHSEnv,
  cabextract,
  makeDesktopItem,
  proton-ge-bin,
  unzip,
  writeShellScript,
  withShaderCompiler ? false,
}:

let
  sources = lib.importJSON ./sources.json;

  compilerMember = "fil3585cb2ea5db13cc0838f8d06b5c9679";
  compilerSha256 = "3e56c1a0867aa04cbca948b3664fcac5d51275865cd044a45a3fd6ce636ee914";
  compilerCab = fetchurl {
    url = "https://download.microsoft.com/download/38ab8f6d-3676-4860-ae84-3361308b9d7f/KIT_BUNDLE_WINDOWSSDK_MEDIACREATION/Installers/61d57a7a82309cd161a854a6f4619e52.cab";
    hash = "sha256-2VHx7vwFFkPtKKC6i+6AQJe7nW5+4wnVwb4E+CcsBIY=";
  };

  vodka-release = stdenvNoCC.mkDerivation {
    pname = "vodka-release";
    inherit (sources) version;

    src = fetchurl {
      inherit (sources) url hash;
    };

    nativeBuildInputs = lib.optional withShaderCompiler cabextract;

    dontConfigure = true;
    dontBuild = true;
    dontFixup = true;

    installPhase = ''
      runHook preInstall
      mkdir -p "$out/share"
      cp -r . "$out/share/vodka"
    ''
    + lib.optionalString withShaderCompiler ''
      mkdir -p "$TMPDIR/cab"
      cabextract -q -L -F ${compilerMember} -d "$TMPDIR/cab" ${compilerCab}
      echo "${compilerSha256}  $TMPDIR/cab/${compilerMember}" | sha256sum -c -
      install -m644 "$TMPDIR/cab/${compilerMember}" "$out/share/vodka/d3dcompiler_47.dll"
    ''
    + ''
      runHook postInstall
    '';

    meta = {
      description = "VODKA Xbox Series compatibility layer (Windows runtime + Linux launcher)";
      homepage = "https://git.gtahub.st/github/git.vodka.build--skuza--vodka";
      # VODKA itself is GPL-3.0-or-later; when withShaderCompiler is enabled,
      # the bundled d3dcompiler_47.dll is from the Microsoft Windows SDK.
      license = lib.licenses.gpl3Plus;
      platforms = [ "x86_64-linux" ];
    };
  };

  targetPkgs =
    pkgs: with pkgs; [
      bashInteractive
      coreutils
      gnugrep
      gnused
      gawk
      findutils
      util-linux
      procps
      which
      curl
      cabextract
      xdg-utils
      umu-launcher
      vulkan-tools
      vulkan-loader
      gtk3
      webkitgtk_4_1
      libsoup_3
      glib
      glib-networking
      cairo
      pango
      gdk-pixbuf
      atk
      harfbuzz
      dbus
      zlib
      libGL
      libdrm
      fontconfig
      freetype
      dejavu_fonts
      gsettings-desktop-schemas
      adwaita-icon-theme
      shared-mime-info
    ];

  profile = ''
    export PROTONPATH="''${PROTONPATH:-${proton-ge-bin.steamcompattool}}"
    export PRESSURE_VESSEL_FILESYSTEMS_RO="''${PRESSURE_VESSEL_FILESYSTEMS_RO:+$PRESSURE_VESSEL_FILESYSTEMS_RO:}/nix/store"
  '';

  launch = writeShellScript "vodka-launch" ''
    set -euo pipefail
    src=${lib.escapeShellArg "${vodka-release}/share/vodka"}
    runtimes=${lib.escapeShellArg "${vodka-runtimes}"}
    version=${lib.escapeShellArg sources.version}
    dest="''${VODKA_INSTALL_DIR:-''${XDG_DATA_HOME:-$HOME/.local/share}/vodka/install}"

    if [ "$(cat "$dest/.vodka-version" 2>/dev/null || true)" != "$version" ]; then
      echo "vodka: creating a writable VODKA $version installation in $dest" >&2
      mkdir -p "$dest"
      cp -r --no-preserve=ownership "$src"/. "$dest"/
      cp -r --no-preserve=ownership "$runtimes"/. "$dest"/
      chmod -R u+w "$dest"
      printf '%s\n' "$version" >"$dest/.vodka-version"
    fi

    # The launcher also creates this itself, but a stale read-only copy (for
    # example from an older package) would keep the install unwritable.
    touch "$dest/.vodka-install.lock"

    export VODKA_HOME="$dest"
    exec "$dest/vodka-launcher" "$@"
  '';

  runtimes = lib.importJSON ./runtimes.json;

  # One shell fragment per package: unpack the archive (or fetch each file
  # directly) and place every member at its final path under $out.
  installRuntime =
    pkg:
    if pkg ? archive then
      "work=$(mktemp -d)\n"
      + "unzip -q -o ${fetchurl { inherit (pkg.archive) url hash; }} -d \"$work\"\n"
      + lib.concatMapStringsSep "\n" (
        m: "install -Dm644 \"$work\"/" + lib.escapeShellArg m.path + " \"$out\"/" + lib.escapeShellArg m.name
      ) pkg.members
      + "\nchmod -R u+w \"$work\"\nrm -rf \"$work\"\n"
    else
      lib.concatMapStringsSep "\n" (
        f: "install -Dm644 ${fetchurl { inherit (f) url hash; }} \"$out\"/" + lib.escapeShellArg f.name
      ) pkg.files
      + "\n";

  vodka-runtimes = stdenvNoCC.mkDerivation {
    name = "vodka-runtimes-${sources.version}";
    nativeBuildInputs = [ unzip ];
    dontUnpack = true;
    buildCommand = ''
      runHook preBuild
      mkdir -p "$out"
      ${lib.concatMapStringsSep "\n" installRuntime runtimes.packages}
      runHook postBuild
    '';
  };
  desktopItem = makeDesktopItem {
    name = "vodka";
    desktopName = "VODKA";
    exec = "vodka";
    icon = "applications-games";
    categories = [ "Game" ];
    comment = "VODKA launcher (Proton/umu)";
  };

  vodka = buildFHSEnv {
    name = "vodka";
    inherit targetPkgs profile;
    runScript = launch;
    extraInstallCommands = ''
      mkdir -p "$out/share/applications"
      cp ${desktopItem}/share/applications/*.desktop "$out/share/applications/"
    '';
    meta = vodka-release.meta // {
      mainProgram = "vodka";
    };
  };

  vodka-fhs = buildFHSEnv {
    name = "vodka-fhs";
    inherit targetPkgs profile;
    runScript = "bash";
  };
in
{
  inherit vodka vodka-fhs vodka-release;
}
