# Official T3 Code Linux .deb, pinned ahead of nixpkgs.
#
# nixpkgs' pkgs/by-name/t3/t3code builds from source (pnpm + a Rust resource
# monitor). From 0.1.16 the desktop pipeline also prebuilds C/Rust helpers
# (browser-secret, hyprland/kde snap-shot, libghostty-vt) and ships vendored
# native modules (onnxruntime, transcribe-cpp, koffi, ffi-rs). The release
# .deb already contains all of that plus the resource monitor, so this
# derivation unpacks it instead of rebuilding.
#
# Version and hashes live in sources.json. Bump with `nix run .#update-t3code`.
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
  pipewire,
  speechd-minimal,
  systemd,
  vulkan-loader,
  wrapGAppsHook3,
  cloudflared,
  codex,
  gh,
  git,
  enableCodex ? true,
  enableGitHub ? true,
  enableGit ? true,
  enableTelemetry ? false,
}:

let
  pin = lib.importJSON ./sources.json;
  system = stdenv.hostPlatform.system;
  source = pin.sources.${system} or (throw "t3code: unsupported system ${system}");

  # Same library set nixpkgs uses for electron-bin, plus the extra sonames
  # the .deb's Depends line declares (libuuid, libXScrnSaver, libXtst).
  runtimeLibs = [
    alsa-lib
    at-spi2-atk
    at-spi2-core
    atk
    cairo
    cups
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
    systemd
    vulkan-loader
  ];

  # The .deb bundles its own t3-resource-monitor next to the app, so the
  # wrapper only has to point cloudflared / git / gh / codex at nixpkgs.
  runtimePackages =
    lib.optional enableCodex codex ++ lib.optional enableGitHub gh ++ lib.optional enableGit git;

  wrapperArgs =
    lib.optionals (runtimePackages != [ ]) [
      "--prefix"
      "PATH"
      ":"
      (lib.makeBinPath runtimePackages)
    ]
    ++ [
      "--set-default"
      "T3CODE_CLOUDFLARED_PATH"
      (lib.getExe cloudflared)
      "--set-default"
      "T3CODE_TELEMETRY_ENABLED"
      (lib.boolToString enableTelemetry)
    ];
in
stdenv.mkDerivation (finalAttrs: {
  pname = "t3code";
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
    wrapGAppsHook3
  ];

  buildInputs = [
    glib
    gsettings-desktop-schemas
    gtk3
  ]
  ++ runtimeLibs;

  # dlopen()'d by Electron / native addons, so autoPatchelfHook misses them.
  runtimeDependencies = map lib.getLib [
    libGL
    libnotify
    libpulseaudio
    libsecret
    pipewire
    speechd-minimal
    vulkan-loader
  ];

  # Bundled ANGLE / ggml libraries dlopen() the system GL and Vulkan loaders.
  # runtimeDependencies only applies to executables.
  appendRunpaths = map (p: "${lib.getLib p}/lib") [
    libGL
    pciutils
    vulkan-loader
  ];

  # musl builds of koffi / ffi-rs ship beside the glibc ones and are unused.
  autoPatchelfIgnoreMissingDeps = [
    "libc.musl-*.so.*"
  ];

  # The launcher is created in postFixup so it can add the Wayland flags.
  dontWrapGApps = true;

  # __structuredAttrs stringifies phases as argv, so backslash-escapes are
  # literals. Quote the path that contains spaces instead.
  installPhase = ''
    runHook preInstall

    appdir="$out/opt/t3code"
    mkdir -p "$appdir" "$out/bin" "$out/share"

    # unpackCmd extracts the deb into the source root, so opt/ and usr/
    # sit next to the builder, not under a source/ directory.
    cp -a "opt/T3 Code (Beta)/." "$appdir/"
    chmod -R u+w "$appdir"

    # chrome-sandbox wants a setuid root bit we cannot grant here. Cyrene
    # enables security.chromiumSuidSandbox, which supplies the namespace
    # sandbox Electron falls back to once this helper is not executable.
    chmod 755 "$appdir/t3code" "$appdir/chrome_crashpad_handler"
    chmod 644 "$appdir/chrome-sandbox" || true

    # Replace the bundled Vulkan loader so it matches the host driver.
    if [ -e "$appdir/libvulkan.so.1" ]; then
      rm -f "$appdir/libvulkan.so.1"
      ln -s "${lib.getLib vulkan-loader}/lib/libvulkan.so.1" "$appdir/libvulkan.so.1"
    fi

    cp -a usr/share/icons "$out/share/icons"
    cp -a usr/share/applications "$out/share/applications"
    if [ -d usr/share/metainfo ]; then
      cp -a usr/share/metainfo "$out/share/metainfo"
    fi

    # Point the desktop entry at the wrapped launcher, not the deb's /opt path.
    # The %U field separator stays; only the quoted binary path is rewritten.
    substituteInPlace "$out/share/applications/t3code.desktop" \
      --replace-fail 'Exec="/opt/T3 Code (Beta)/t3code" %U' "Exec=$out/bin/t3code %U"

    runHook postInstall
  '';

  # wrapGAppsHook3 provides makeBinaryWrapper, which cannot expand the shell
  # variables in --add-flags, hence makeShellWrapper.
  postFixup = ''
    makeShellWrapper "$out/opt/t3code/t3code" "$out/bin/t3code" \
      "''${gappsWrapperArgs[@]}" \
      ${lib.escapeShellArgs wrapperArgs} \
      --add-flags "\''${NIXOS_OZONE_WL:+\''${WAYLAND_DISPLAY:+--ozone-platform-hint=auto --enable-features=WaylandWindowDecorations}}"
  '';

  meta = {
    description = "Desktop GUI for coding agents";
    homepage = "https://t3.codes";
    downloadPage = "https://github.com/pingdotgg/t3code/releases";
    changelog = "https://github.com/pingdotgg/t3code/releases/tag/v${finalAttrs.version}";
    license = lib.licenses.mit;
    sourceProvenance = with lib.sourceTypes; [ binaryNativeCode ];
    platforms = lib.attrNames pin.sources;
    mainProgram = "t3code";
  };
})
