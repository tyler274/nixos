# Official Freebuff Desktop Linux .deb. Not in nixpkgs.
#
# The deb installs the Electron app under /opt/Freebuff (binary `freebuff`)
# and bundles git, node, bun, and ripgrep under resources/. Version and
# hashes live in sources.json. Bump with `nix run .#update-freebuff`.
{
  lib,
  stdenv,
  fetchurl,
  dpkg,
  alsa-lib,
  at-spi2-atk,
  at-spi2-core,
  atk,
  autoPatchelfHook,
  cairo,
  cups,
  curl,
  dbus,
  expat,
  glib,
  gsettings-desktop-schemas,
  gtk3,
  libGL,
  libdrm,
  libgbm,
  libnotify,
  libpulseaudio,
  libsecret,
  libuuid,
  libx11,
  libxcb,
  libxcomposite,
  libxdamage,
  libxext,
  libxfixes,
  libxkbcommon,
  libxkbfile,
  libxrandr,
  libxshmfence,
  libXScrnSaver,
  libXtst,
  makeShellWrapper,
  nspr,
  nss,
  pango,
  pciutils,
  perl,
  pipewire,
  speechd-minimal,
  systemd,
  vulkan-loader,
  wrapGAppsHook3,
  zlib,
}:

let
  pin = lib.importJSON ./sources.json;
  system = stdenv.hostPlatform.system;
  source = pin.sources.${system} or (throw "freebuff: unsupported system ${system}");

  # Same library set nixpkgs uses for electron-bin, plus the extra sonames
  # the .deb's Depends line declares (libuuid, libXScrnSaver, libXtst) and
  # the libraries the bundled git and node binaries link.
  runtimeLibs = [
    alsa-lib
    at-spi2-atk
    at-spi2-core
    atk
    cairo
    cups
    curl
    dbus
    expat
    glib
    gtk3
    libdrm
    libgbm
    libnotify
    libpulseaudio
    libsecret
    libuuid
    libx11
    libxcb
    libxcomposite
    libxdamage
    libxext
    libxfixes
    libxkbcommon
    libxkbfile
    libxrandr
    libxshmfence
    libXScrnSaver
    libXtst
    nspr
    nss
    pango
    pciutils
    pipewire
    speechd-minimal
    stdenv.cc.cc.lib
    systemd
    vulkan-loader
    zlib
  ];
in
stdenv.mkDerivation (finalAttrs: {
  pname = "freebuff";
  inherit (pin) version;

  src = fetchurl {
    inherit (source) url hash;
  };

  __structuredAttrs = true;
  strictDeps = true;

  unpackCmd = "dpkg-deb -x $src source";

  nativeBuildInputs = [
    autoPatchelfHook
    dpkg
    makeShellWrapper
    perl
    wrapGAppsHook3
  ];

  buildInputs = [
    glib
    gsettings-desktop-schemas
    gtk3
  ]
  ++ runtimeLibs;

  # dlopen()'d by Electron, so autoPatchelfHook misses them.
  runtimeDependencies = map lib.getLib [
    libGL
    libnotify
    libpulseaudio
    libsecret
    pipewire
    speechd-minimal
    vulkan-loader
  ];

  # Bundled libraries dlopen() the system GL and Vulkan loaders.
  # runtimeDependencies only applies to executables.
  appendRunpaths = map (p: "${lib.getLib p}/lib") [
    libGL
    vulkan-loader
  ];

  # The launcher is created in postFixup so it can add the Wayland flags.
  dontWrapGApps = true;

  # __structuredAttrs stringifies phases as argv, so backslash-escapes are
  # literals. Quote the path that contains spaces instead.
  installPhase = ''
    runHook preInstall

    appdir="$out/opt/freebuff"
    mkdir -p "$appdir" "$out/bin" "$out/share"

    # unpackCmd extracts the deb into the source root, so opt/ and usr/
    # sit next to the builder, not under a source/ directory.
    cp -a opt/Freebuff/. "$appdir/"
    chmod -R u+w "$appdir"

    # chrome-sandbox wants a setuid root bit we cannot grant here. Cyrene
    # enables security.chromiumSuidSandbox, which supplies the namespace
    # sandbox Electron falls back to once this helper is not executable.
    chmod 755 "$appdir/freebuff" "$appdir/chrome_crashpad_handler"
    chmod 644 "$appdir/chrome-sandbox" || true

    # Replace the bundled Vulkan loader so it matches the host driver.
    if [ -e "$appdir/libvulkan.so.1" ]; then
      rm -f "$appdir/libvulkan.so.1"
      ln -s "${lib.getLib vulkan-loader}/lib/libvulkan.so.1" "$appdir/libvulkan.so.1"
    fi

    # Bundled git helpers use #!/bin/sh and #!/usr/bin/perl.
    patchShebangs "$appdir/resources/git"

    cp -a usr/share/icons "$out/share/icons"
    cp -a usr/share/applications "$out/share/applications"

    # Point the desktop entry at the wrapped launcher, not the deb's /opt path.
    substituteInPlace "$out/share/applications/freebuff.desktop" \
      --replace-fail 'Exec=/opt/Freebuff/freebuff %U' "Exec=$out/bin/freebuff %U"

    runHook postInstall
  '';

  # wrapGAppsHook3 provides makeBinaryWrapper, which cannot expand the shell
  # variables in --add-flags, hence makeShellWrapper.
  postFixup = ''
    makeShellWrapper "$out/opt/freebuff/freebuff" "$out/bin/freebuff" \
      "''${gappsWrapperArgs[@]}" \
      --add-flags "\''${NIXOS_OZONE_WL:+\''${WAYLAND_DISPLAY:+--ozone-platform-hint=auto --enable-features=WaylandWindowDecorations}}"
  '';

  meta = {
    description = "Freebuff desktop client";
    homepage = "https://freebuff.com/free";
    downloadPage = "https://github.com/CodebuffAI/codebuff-community/releases";
    changelog = "https://github.com/CodebuffAI/codebuff-community/releases/tag/freebuff-desktop-v${finalAttrs.version}";
    # The deb control file records License: unknown.
    license = lib.licenses.unfree;
    sourceProvenance = with lib.sourceTypes; [ binaryNativeCode ];
    platforms = lib.attrNames pin.sources;
    mainProgram = "freebuff";
  };
})
