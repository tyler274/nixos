{
  config,
  pkgs,
  lib,
  inputs,
  ...
}:

let
  edgeDesktopEntry = noDisplay: {
    name = "Microsoft Edge";
    genericName = "Web Browser";
    exec = "microsoft-edge %U";
    icon = "microsoft-edge";
    terminal = false;
    startupNotify = true;
    inherit noDisplay;
    settings.StartupWMClass = "microsoft-edge";
    categories = [ "Network" "WebBrowser" ];
    mimeType = [
      "text/html"
      "application/xhtml+xml"
      "x-scheme-handler/http"
      "x-scheme-handler/https"
      "x-scheme-handler/microsoft-edge"
    ];
    actions = {
      new-window = {
        name = "New Window";
        exec = "microsoft-edge";
      };
      new-private-window = {
        name = "New InPrivate Window";
        exec = "microsoft-edge --inprivate";
      };
    };
  };
in
{
  imports = [
    inputs.mini-diarium.homeModules.default
    ./bitwarden.nix
    ./halloy.nix
    ./linear.nix
    ./agent-desktop-tools.nix
  ];

  bitwarden.enable = true;

  # Encrypted, local-first journaling app (packaged from the mini-diarium flake).
  programs.mini-diarium = {
    enable = true;
    package = inputs.mini-diarium.packages.${pkgs.stdenv.hostPlatform.system}.default.overrideAttrs (old: {
      # The cargo setup hook selects system SQLite instead of rusqlite's bundled copy.
      buildInputs = (old.buildInputs or [ ]) ++ [ pkgs.sqlite ];
    });
  };

  # Firefox, Thunderbird, Signal, Edge, Fractal and Halloy are installed by
  # modules/nixos/desktop-common.nix, where the firejail wrapper wins their
  # bin/ entry. A copy here would come first on PATH and skip firejail, so
  # Home Manager manages their config only (package = null).
  programs.firefox = {
    enable = true;
    nativeMessagingHosts = [ pkgs.kdePackages.plasma-browser-integration ];
    configPath = "${config.xdg.configHome}/mozilla/firefox";
    package = null;
  };

  #programs.nheko.enable = true;

  home.packages = with pkgs; [
    discord
    stable-pkgs.telegram-desktop

    wowup-cf

    gcc
    cmake
    gnumake
    pkg-config
    freetype
    mold
    # Cyrene adds elyld-ld here during its world rebuild (hosts/cyrene/world-rebuild.nix).
    rustup
    dotnet-sdk_10


    #(appimage-run.override {
    #  extraPkgs = pkgs: [ nss swt webkitgtk_4_1 glib-networking ];
    #})
    glib-networking

    blender
    krita
    # Unmaintained and removed from nixpkgs
    #stable-pkgs.cura
    reaper
    lycheeslicer
    cura-appimage
    orca-slicer
    snapmaker-orca
    snapmaker-orca-update
    # VODKA launcher (FHS + umu + GE-Proton); vodka-fhs runs dev builds from ~/code/vodka
    vodka
    vodka-fhs
    # ViceLauncher (native Rust launcher for the public GTA VI port projects)
    vicelauncher

    # LARP More Better (Windows-only launcher, run under Wine + vkd3d-proton)
    larp-more-better

    vlc
    mpv
    spotify
    yt-dlp

    xivlauncher
    lutris
    faugus-launcher
    # unstable chiaki fails to build because CMake runs python3 on nixpkgs'
    # bash-wrapped nanopb_generator.py; stable-pkgs ships the same version cached.
    stable-pkgs.chiaki
    protonup-qt

    libreoffice-qt-stable
    # Not available on x86_64-linux wow
    # libreoffice-bin
    kdePackages.ark
    qbittorrent

    kdePackages.ksshaskpass
    kdePackages.qtstyleplugin-kvantum
    kdePackages.yakuake
    kdePackages.plasma-browser-integration
    kdePackages.filelight

    opensnitch-ui
    metasploit
    armitage
    matrix-conduit

    liquidctl

    wayland
    betterdiscordctl
    #rpcs3
    shadps4
    shadps4-qtlauncher

    androidsdk
    android-studio-full
    android-tools

    pocket-casts

    zed-editor
    obsidian
    #sublime4
    imhex
    # Bambu Studio's plate/model preview renders blank when glvnd
    # dispatches GLX/EGL to the NVIDIA vendor library, so force Mesa
    # (the machine's /run/opengl-driver carries both vendor JSONs).
    # Wrapping via symlinkJoin instead of overrideAttrs avoids
    # rebuilding the CUDA-overridden derivation; the desktop entry's
    # relative `Exec=bambu-studio` resolves to this wrapper via PATH.
    # See https://www.reddit.com/r/BambuLab/comments/1kx4v59/
    (symlinkJoin {
      name = "bambu-studio-mesa-glvnd";
      paths = [ bambu-studio ];
      nativeBuildInputs = [ makeWrapper ];
      postBuild = ''
        wrapProgram $out/bin/bambu-studio \
          --set __GLX_VENDOR_LIBRARY_NAME mesa \
          --set __EGL_VENDOR_LIBRARY_FILENAMES /run/opengl-driver/share/glvnd/egl_vendor.d/50_mesa.json \
          --set MESA_LOADER_DRIVER_OVERRIDE zink \
          --set GALLIUM_DRIVER zink
      '';
    })

    slack
    #linear
  ];

  # Editors can export private NSS/GTK libraries that are incompatible with
  # Firefox. Sanitize only its desktop launch, before its own wrapper runs.
  xdg.desktopEntries.firefox = {
    name = "Firefox";
    genericName = "Web Browser";
    exec = "${pkgs.coreutils}/bin/env -u LD_LIBRARY_PATH -u LD_PRELOAD firefox --name firefox %U";
    icon = "firefox";
    terminal = false;
    startupNotify = true;
    settings.StartupWMClass = "firefox";
    categories = [ "Network" "WebBrowser" ];
    mimeType = [
      "text/html"
      "text/xml"
      "application/xhtml+xml"
      "application/vnd.mozilla.xul+xml"
      "x-scheme-handler/http"
      "x-scheme-handler/https"
    ];
    actions = {
      new-window = {
        name = "New Window";
        exec = "${pkgs.coreutils}/bin/env -u LD_LIBRARY_PATH -u LD_PRELOAD firefox --new-window %U";
      };
      new-private-window = {
        name = "New Private Window";
        exec = "${pkgs.coreutils}/bin/env -u LD_LIBRARY_PATH -u LD_PRELOAD firefox --private-window %U";
      };
      profile-manager-window = {
        name = "Profile Manager";
        exec = "${pkgs.coreutils}/bin/env -u LD_LIBRARY_PATH -u LD_PRELOAD firefox --ProfileManager";
      };
    };
  };

  # Edge's shipped desktop files exec its store path, bypassing the firejail
  # wrapper on PATH. Shadow both IDs (the portal uses com.microsoft.Edge).
  xdg.desktopEntries.microsoft-edge = edgeDesktopEntry false;
  xdg.desktopEntries."com.microsoft.Edge" = edgeDesktopEntry true;

  # desktopEntries installs a package, not an xdg.dataFile. Explicitly manage
  # the local override too, so it cannot shadow future launcher updates.
  xdg.dataFile."applications/firefox.desktop" = {
    force = true;
    source =
      let
        entry = config.xdg.desktopEntries.firefox;
        desktop = pkgs.makeDesktopItem {
          name = "firefox";
          desktopName = entry.name;
          inherit (entry) exec icon genericName terminal startupNotify categories actions;
          mimeTypes = entry.mimeType;
          extraConfig = entry.settings;
        };
      in
      "${desktop}/share/applications/firefox.desktop";
  };

  xdg.mimeApps = {
    enable = true;
    defaultApplications = {
      "text/html" = [ "firefox.desktop" ];
      "x-scheme-handler/http" = [ "firefox.desktop" ];
      "x-scheme-handler/https" = [ "firefox.desktop" ];
      "application/pdf" = [ "firefox.desktop" ];
      "video/mp4" = [ "mpv.desktop" ];
      "video/mkv" = [ "mpv.desktop" ];
      "audio/mpeg" = [ "mpv.desktop" ];
      "image/png" = [ "org.kde.gwenview.desktop" ];
      "image/jpeg" = [ "org.kde.gwenview.desktop" ];
      # Application-registered URI schemes - kept here so HM owns the full
      # file and KDE additions do not accumulate between rebuilds.
      "x-scheme-handler/capacities" = [ "capacities.desktop" ];
      # Lychee Slicer 7.6.2+ logs in via the browser and returns the session
      # through a lycheeslicer:// redirect; without this handler login never
      # completes (the nixpkgs desktop file registers no URL scheme).
      "x-scheme-handler/lycheeslicer" = [ "lycheeslicer.desktop" ];
    };
  };
  # Force-overwrite mimeapps.list on every activation so KDE's in-session
  # edits (which turn the symlink into a plain file) cannot block future
  # switches when the .hm-backup slot is already occupied.
  xdg.configFile."mimeapps.list".force = true;

  # The desktop file shipped by the nixpkgs lycheeslicer package
  # ("Lychee Slicer.desktop") lacks %u and the lycheeslicer:// scheme, so it
  # cannot receive the browser-login callback. Provide a corrected entry that
  # the mimeapps handler above points at.
  xdg.desktopEntries.lycheeslicer = {
    name = "Lychee Slicer";
    genericName = "Resin Slicer";
    comment = "All-in-one 3D slicer for Resin and Filament";
    exec = "lycheeslicer %u";
    terminal = false;
    categories = [ "Graphics" ];
    mimeType = [
      "model/stl"
      "x-scheme-handler/lycheeslicer"
    ];
  };
  # Shadow the package's own "Lychee Slicer.desktop" so the launcher only
  # shows the corrected entry above.
  xdg.desktopEntries."Lychee Slicer" = {
    name = "LycheeSlicer";
    noDisplay = true;
  };

  # Android development: pin the AVD home so avdmanager and the emulator
  # always agree on where virtual devices live.  Without this the emulator
  # searches $HOME/.android/avd but avdmanager may write to a different path,
  # causing "Unknown AVD name" errors at boot time.
  # TODO: Double check these are correct.
  home.sessionVariables.ANDROID_AVD_HOME = "${config.home.homeDirectory}/.android/avd";

  home.activation.createAndroidAvdDir = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
    run mkdir -p "${config.home.homeDirectory}/.android/avd"
  '';
}
