{
  config,
  pkgs,
  lib,
  ...
}:

{
  imports = [
    ./bitwarden.nix
    ./clamav.nix
  ];

  bitwarden.enable = true;

  services.xserver = {
    enable = true;
    xkb.layout = "us";
    videoDrivers = lib.mkDefault [ "modesetting" ];
  };

  services.displayManager.sddm = {
    enable = true;
    wayland.enable = true;
    wayland.compositor = "kwin";
  };
  services.desktopManager.plasma6.enable = true;

  services.pipewire = {
    enable = true;
    alsa.enable = true;
    alsa.support32Bit = true;
    pulse.enable = true;
  };

  environment.systemPackages = with pkgs; [
    # Provides `pw-jack` for running JACK apps on PipeWire on demand.
    pipewire.jack

    # The apps programs.firejail.wrappedBinaries confines (below). They must
    # be installed here, not by Home Manager: the per-user profile comes
    # before /run/current-system/sw/bin on PATH, so a Home Manager copy runs
    # unconfined. Here the wrapper (meta.priority = -1) wins bin/, and the
    # packages still supply the desktop files and icons.
    firefox
    thunderbird-bin
    signal-desktop
    microsoft-edge
    fractal
    halloy
  ];

  hardware = {
    # /dev/uinput for kde-wayland-agent-tools (modules/home/agent-desktop-tools.nix):
    # KWin offers no virtual-keyboard protocol, so agent input goes through a
    # uinput device. Until now only Steam's uaccess udev rule exposed it; this
    # makes the access explicit (uinput group, 0660) and survives Steam changes.
    uinput.enable = true;
    bluetooth = {
      enable = true;
      package = pkgs.bluez5-experimental;
    };
    sane = {
      enable = true;
      extraBackends = [ pkgs.sane-airscan ];
    };
  };

  services.pulseaudio.enable = false;

  services.printing = {
    enable = true;
    drivers = [ pkgs.cnijfilter2 ];
  };

  services.avahi = {
    enable = true;
    openFirewall = true;
    nssmdns4 = true;
  };

  services.opensnitch.enable = true;

  services.mullvad-vpn.enable = true;
  services.fwupd.enable = true;

  programs.kdeconnect.enable = false;
  programs.partition-manager.enable = true;

  services.jackett = {
    enable = true;
  };

  services.flaresolverr = {
    enable = true;
  };

  # Chromium is wrapped with bwrap so PartitionAlloc does not see
  # /etc/ld-nix.so.preload. nixpkgs' flaresolverr unit uses DynamicUser,
  # PrivateUsers, RestrictNamespaces=user, and CapabilityBoundingSet
  # without CAP_SYS_ADMIN, so that bwrap cannot clone a user namespace
  # and the service crash-loops ("Chrome / Chromium version not
  # detected"). Hide the preload in the unit's mount namespace instead;
  # the wrapper then execs Chromium directly (see allocator-exclusions.nix).
  systemd.services.flaresolverr.serviceConfig.BindReadOnlyPaths =
    let
      empty = pkgs.writeText "empty-ld-nix.so.preload" "";
    in
    [
      "${empty}:/etc/ld-nix.so.preload"
      "${empty}:/etc/static/ld-nix.so.preload"
    ];

  programs.obs-studio = {
    enable = true;
    enableVirtualCamera = true;
  };

  programs.firejail = {
    enable = true;
    wrappedBinaries =
      let
        # Hide the system malloc preload. Firejail profiles typically set
        # noroot, which blocks the bubblewrap wrap in allocator-exclusions.nix
        # from creating a user namespace; blacklisting the file here is what
        # actually opts these binaries out when launched via firejail.
        hideSystemMalloc = "--blacklist=/etc/ld-nix.so.preload";
      in
      {
        signal-desktop = {
          executable = "${pkgs.signal-desktop}/bin/signal-desktop --enable-features=UseOzonePlatform,WaylandWindowDecorations --ozone-platform=wayland";
          profile = "${pkgs.firejail}/etc/firejail/signal-desktop.profile";
          extraArgs = [
            hideSystemMalloc
            "--env=LC_ALL=C"
            "--env=GTK_THEME=Adwaita:dark"
          ];
        };
        firefox = {
          executable = "${lib.getBin pkgs.firefox}/bin/firefox";
          profile = "${pkgs.firejail}/etc/firejail/firefox.profile";
          extraArgs = [ hideSystemMalloc ];
        };
        thunderbird = {
          executable = "${lib.getBin pkgs.thunderbird-bin}/bin/thunderbird";
          profile = "${pkgs.firejail}/etc/firejail/thunderbird-wayland.profile";
          extraArgs = [ hideSystemMalloc ];
        };
        microsoft-edge = {
          executable = "${pkgs.microsoft-edge}/bin/microsoft-edge --enable-features=WebRTCPipeWireCapturer,UseOzonePlatform,WaylandWindowDecorations --ozone-platform=wayland";
          profile = "${pkgs.firejail}/etc/firejail/microsoft-edge.profile";
          extraArgs = [ hideSystemMalloc ];
        };
        fractal = {
          executable = "${pkgs.fractal}/bin/fractal";
          profile = "${pkgs.firejail}/etc/firejail/fractal.profile";
        };
        halloy = {
          executable = "${pkgs.halloy}/bin/halloy";
          profile = "${pkgs.firejail}/etc/firejail/halloy.profile";
        };
      };
  };

  # Firefox and Edge (via firefox-common / blink-common) whitelist only
  # ${DOWNLOADS} under $HOME, then mount a tmpfs over the rest. The file
  # dialog still lists every directory, but anything not whitelisted is an
  # empty stand-in, so the picker looks like a fake home and saves land
  # nowhere real. disable-xdg.inc also blacklists the other XDG dirs.
  # Re-open the folders people actually upload from and download to. The
  # rest of $HOME (dotfiles, keys, mail) stays hidden.
  #
  # A native-messaging / nodbus exception used to live here and did not
  # fix that problem, so it is gone.
  environment.etc."firejail/firefox.local".text = ''
    ignore blacklist ''${DOCUMENTS}
    ignore blacklist ''${DESKTOP}
    ignore blacklist ''${PICTURES}
    ignore blacklist ''${VIDEOS}
    ignore blacklist ''${MUSIC}
    ignore blacklist ''${PROJECTS}
    whitelist ''${DOCUMENTS}
    whitelist ''${DESKTOP}
    whitelist ''${PICTURES}
    whitelist ''${VIDEOS}
    whitelist ''${MUSIC}
    whitelist ''${PROJECTS}
  '';
  environment.etc."firejail/microsoft-edge.local".text = ''
    ignore blacklist ''${DOCUMENTS}
    ignore blacklist ''${DESKTOP}
    ignore blacklist ''${PICTURES}
    ignore blacklist ''${VIDEOS}
    ignore blacklist ''${MUSIC}
    ignore blacklist ''${PROJECTS}
    whitelist ''${DOCUMENTS}
    whitelist ''${DESKTOP}
    whitelist ''${PICTURES}
    whitelist ''${VIDEOS}
    whitelist ''${MUSIC}
    whitelist ''${PROJECTS}
  '';

  programs.steam = {
    enable = true;
    remotePlay.openFirewall = true;
    dedicatedServer.openFirewall = true;
  };

  programs.ghidra = {
    enable = true;
    gdb = true;
  };

  xdg.portal = {
    enable = true;
    extraPortals = with pkgs; [
      kdePackages.xdg-desktop-portal-kde
    ];
  };

  security = {
    apparmor.enable = true;
    # Terminate confined processes that lack an AppArmor profile rather than
    # running them unconfined; prevents profile-less software from silently
    # bypassing MAC enforcement.
    apparmor.killUnconfinedConfinables = true;
    chromiumSuidSandbox.enable = true;
    pam.services.kwallet = {
      name = "kwallet";
      enableKwallet = true;
    };
  };

  environment.sessionVariables = {
    NIXOS_OZONE_WL = "1";
    MOZ_ENABLE_WAYLAND = "1";
    STEAM_EXTRA_COMPAT_TOOLS_PATHS = "\${HOME}/.steam/root/compatibilitytools.d";
  };

  environment.etc = {
    "wireplumber/bluetooth.lua.d/51-bluez-config.lua".text = ''
      bluez_monitor.properties = {
        ["bluez5.enable-sbc-xq"] = true,
        ["bluez5.enable-msbc"] = true,
        ["bluez5.enable-hw-volume"] = true,
        ["bluez5.headset-roles"] = "[ hsp_hs hsp_ag hfp_hf hfp_ag ]"
      }
    '';
  };

  fonts.packages = with pkgs; [
    # Hack patched with Nerd Font glyphs (powerline + icon Private Use Area
    # ranges) so terminals/starship/fastfetch render icons instead of tofu.
    nerd-fonts.hack
    # Catch-all icon fallback for any app whose font isn't Nerd-patched.
    nerd-fonts.symbols-only
    noto-fonts
    noto-fonts-cjk-sans
    noto-fonts-color-emoji
  ];
}
