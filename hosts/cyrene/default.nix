{
  config,
  pkgs,
  lib,
  inputs,
  ...
}:

{
  imports = [
    ../../modules/nixos/common.nix
    ../../modules/nixos/desktop-common.nix
    ../../modules/nixos/amd.nix
    # Superseded by the Plasma 6.7 overlay (flake.nix): 6.7 rewrote the DRM
    # color pipeline, so the manual KWin source patching is no longer needed
    # and its 6.6-era patch would fail to apply against 6.7 sources.
    # ../../modules/nixos/kwin-git.nix
    ../../modules/nixos/zfs-home.nix
    ../../modules/nixos/nvidia.nix
    ../../modules/nixos/nvbroadcast.nix
    ../../modules/nixos/ollama.nix
    ../../modules/nixos/steam-usb.nix
    ../../modules/nixos/xtool-studio
    ../../modules/nixos/chitubox
    ./hardware-configuration.nix
    ./radios.nix
    ./scratch.nix
    ./ccache.nix
    ./world-rebuild.nix
    ./elysian-sandbox.nix
    ./github-runners.nix
    ./subhost-l1.nix
    ./zfs
    inputs.aagl.nixosModules.default
  ];

  # Match ZFS snapshot retention (hosts/cyrene/zfs/lib.nix): two weeks.
  nix.gc.options = lib.mkForce "--delete-older-than 14d";

  # Paused: builds come from the binary cache. See ./world-rebuild.nix.
  # Before re-enabling, also consider turning nix.gc.automatic off: GC sweeps
  # unrooted build progress between --keep-going attempts.
  cyrene.worldRebuild = {
    enable = false;
    # Multi-hour leaf packages substituted from stock x86_64-linux binary
    # caches during world rebuilds so the full Cyrene OS + desktop rebuilds
    # in hours rather than days. Set to `[]` for a 100% from-source rebuild.
    cachedPackages = [
      # Browsers, web engines, Electron
      "chromium"
      "firefox"
      "electron-source"
      "webkitgtk_4_1"
      "webkitgtk_6_0"
      "spidermonkey_140"
      "flaresolverr"
      # CUDA / ML / AI giants
      "ollama-cuda"
      "onnxruntime"
      "python3Packages.onnxruntime"
      "python3Packages.torch"
      "python3Packages.torchvision"
      "python3Packages.triton"
      "opencv"
      # Massive desktop / creative / slicing / editor leaf apps
      "blender"
      "libreoffice-qt-stable"
      "krita"
      "orca-slicer"
      "calibre"
      "zed-editor"
      "signal-desktop"
      "bitwarden-desktop"
      "mullvad-vpn"
      "obs-studio"
      "wine"
      "wine64"
      "shadps4"
      "shadps4-qtlauncher"
      "imhex"
      "fractal"
      "matrix-conduit"
      "duckdb"
      "metasploit"
      "androidsdk"
      "android-studio-full"
      # Multi-hour language-VM / compiler leaf toolchains (.NET VMR, GHC, JDK, V8)
      "deno"
      "dotnet-sdk_10"
      "jellyfin"
      "jackett"
      "xivlauncher"
      "ghidra"
      "armitage"
      "nix-output-monitor"
      "nixfmt"
      "shellcheck"
      "pandoc"
      "noto-fonts-color-emoji"
      "jre21_minimal"
      "openjdk8"
      "openjdk11"
      "openjdk17"
      "openjdk17_headless"
      "openjdk21"
      "openjdk21_headless"
      "openjdk25"
    ];
  };

  networking = {
    hostName = "Cyrene";
    networkmanager.enable = true;
    nftables.enable = true;
    firewall = {
      enable = true;
      allowedTCPPorts = [ ];
    };
  };

  # Swap on the Samsung 990 PRO (took over swap+scratch duty from the 980
  # PRO, which now holds the persistent ccache - see ccache.nix).
  # part1 = 512 GiB swap; part2 = Nix build scratch (see scratch.nix).
  # Encrypted with a fresh random key on every boot (crypttab in scratch.nix)
  # so no sensitive data is written to disk in plaintext. zswap (zfs/boot.nix)
  # requires at least one physical swap device as its backing store, so this
  # must stay non-empty. Do not switch this back to randomEncryption: that
  # path waits on systemd-modules-load, which NVIDIA regularly overruns.
  swapDevices = [
    {
      device = "/dev/mapper/swap";
      options = [ "x-systemd.requires=systemd-cryptsetup@swap.service" ];
    }
  ];

  hardware.nvidia.package = config.boot.kernelPackages.nvidiaPackages.latest;

  services.earlyoom = {
    enable = false;
    # Kill when free RAM drops below 5% (~3.2 GiB) or free swap below 10%.
    freeMemThreshold = 5;
    freeSwapThreshold = 10;
    # Prefer killing nix build workers over other processes.
    extraArgs = [
      "--prefer"
      "^nix"
    ];
  };

  #programs.ccache.packageNames = [
  #  "ffmpeg"
  #  "blender"
  #  "firefox"
  #  "firefox-unwrapped"
  #  "chromium"
  #  "chromium-unwrapped"
  #  "opencv"
  #  "libreoffice"
  #  "libreoffice-fresh"
  #  "libreoffice-qt-fresh"
  #  "electron"
  #  "electron-unwrapped"
  #  "kdePackages.qtwebengine"
  #  "qt6.qtwebengine"
  #  "kdePackages.krita"
  #  "onnxruntime"
  #];
  # programs.chromium.enablePlasmaBrowserIntegration = true;
  programs.gamescope.enable = true;
  programs.gamemode.enable = true;

  # NV Broadcast: AI virtual camera and microphone effects (overlays/nvbroadcast).
  # Its virtual camera needs a v4l2loopback device. OBS already declares one
  # (modules/nixos/desktop-common.nix, /dev/video1), and modprobe combines all
  # `options v4l2loopback` lines for one kernel module, so a second line would
  # clash. Declare both devices once below instead.
  programs.nvbroadcast = {
    enable = true;
    v4l2loopback = {
      configureModule = false;
      videoNr = 10;
    };
  };

  # Replaces OBS's own v4l2loopback declaration: one instance, two devices.
  programs.obs-studio.enableVirtualCamera = lib.mkForce false;
  boot.extraModprobeConfig = ''
    # /dev/video1 = OBS virtual camera, /dev/video10 = NV Broadcast.
    options v4l2loopback devices=2 video_nr=1,10 card_label="OBS Cam,NVbroadcast" exclusive_caps=1,1 max_buffers=4,4
  '';

  # Enable the anime game launchers
  programs.anime-game-launcher.enable = true; # Adds launcher and /etc/hosts rules
  programs.anime-games-launcher = {
    enable = true;
    package = pkgs.anime-games-launcher.override {
      unwrapped = pkgs.anime-games-launcher.unwrapped.overrideAttrs (old: {
        # The cargo hook forces system AWS-LC, which this package doesn't supply.
        dontCargoUseSystemLibs = true;
        nativeBuildInputs = (old.nativeBuildInputs or [ ]) ++ [ pkgs.cmake ];
      });
    };
  };
  programs.honkers-railway-launcher.enable = true;
  programs.honkers-launcher.enable = true;
  programs.wavey-launcher.enable = true;
  programs.sleepy-launcher = {
    enable = true;
    package = pkgs.sleepy-launcher.override {
      unwrapped = pkgs.sleepy-launcher.unwrapped.overrideAttrs (old: {
        # Like anime-games-launcher, this needs its bundled AWS-LC.
        dontCargoUseSystemLibs = true;
        nativeBuildInputs = (old.nativeBuildInputs or [ ]) ++ [ pkgs.cmake ];
      });
    };
  };

  #nixpkgs.overlays = [
  #  (self: super: {
  #    openldap = super.openldap.overrideAttrs (_: { doCheck = false; });
  #  })
  #  (self: super: {
  #    binutils = super.lib.hiPrio super.binutils;
  #    binutils-unwrapped = super.lib.hiPrio super.binutils-unwrapped;
  #  })
  #];

  users.users.luluco = {
    isNormalUser = true;
    # Keep the user systemd manager (and the Hermes Agent units in
    # modules/home/hermes-agent.nix) running after logout.
    linger = true;
    extraGroups = [
      "wheel"
      "networkmanager"
      "scanner"
      "lp"
      "docker"
      # kw-input (modules/home/agent-desktop-tools.nix) writes /dev/uinput.
      "uinput"
    ];
  };

  # Second account. NixOS users are declarative: without this block there is no
  # phainon entry in /etc/passwd, so passwd/login/chown-by-name all fail even
  # though the ZFS home dataset is already mounted at /home/phainon. mutableUsers
  # defaults to true, so `passwd phainon` works after the next rebuild. Add
  # "wheel" here if this account needs sudo.
  users.users.phainon = {
    isNormalUser = true;
    extraGroups = [ "networkmanager" ];
  };

  # ~/.ssh ended up root-owned after the reinstall (root wrote into it before
  # the user ever logged in), which made home-manager-luluco.service fail at
  # boot: "ln: failed to create symbolic link '/home/luluco/.ssh/config':
  # Permission denied". Applied at boot and on every activation.
  systemd.tmpfiles.rules = [
    "d /home/luluco/.ssh 0700 luluco users -"
  ];

  # Modern Nix expects ~/.local/state/nix/profiles to already exist before it
  # will write a profile generation into it, but nothing creates that
  # directory ahead of time. On the very first home-manager activation for a
  # user (e.g. this first switch from CyreneMinimal to the full Cyrene
  # config), that leaves nothing there yet and activation aborts with
  # "could not find suitable profile directory". Piggyback on the
  # home-manager-<user> unit's own (correct) RequiresMountsFor=$HOME
  # ordering so this runs after the ZFS home dataset is mounted, as the same
  # user, before activation proper.
  # https://github.com/nix-community/home-manager/issues/4403
  systemd.services."home-manager-luluco".preStart = lib.mkBefore ''
    mkdir -p "$HOME/.local/state/nix/profiles"
  '';

  # Bitwarden Desktop serves the SSH agent on Cyrene (bitwarden.sshAgent below).
  programs.ssh.startAgent = false;

  home-manager.users.luluco = { config, lib, ... }: {
    imports = [
      ../../modules/home/common.nix
      ../../modules/home/desktop.nix
      ../../modules/home/plasma.nix
      ../../modules/home/hermes-agent.nix
      ../../modules/home/orca.nix
    ];
    home.stateVersion = "25.11";

    bitwarden.sshAgent = true;

    # Blood compiler's version-matched agent skill (kept out of repo .agents/skills/
    # so skills-drift.yml only checks tyler274/agent-skills).
    home.file.".agents/skills/blood".source = "${pkgs.blood}/share/blood/skill";
    home.file.".claude/skills/blood".source = "${pkgs.blood}/share/blood/skill";

    # Select the matching key in Bitwarden even when a shell or IDE inherits
    # a stale SSH_AUTH_SOCK from the system agent.
    programs.ssh.settings."github.com" = lib.hm.dag.entryBefore [ "*" ] {
      IdentityAgent = config.home.sessionVariables.SSH_AUTH_SOCK;
      IdentityFile = "~/.ssh/id_ed25519.pub";
    };

    home.packages = with pkgs; [
      nvtop
      zenith-nvidia
      gwe
      nut
      code-cursor-fhs
      antigravity-hub
      antigravity-ide-fhs
      t3code
      freebuff
      blood
      # Pin CUDA 13.2 (matches NVIDIA cuda-samples upstream target).
      # Re-enable after uncommenting nixpkgs.config.cudaSupport = true above.
      # cudaPackages_13_2.cudatoolkit
      # cudaPackages_13_2.cudnn
      # cudaPackages_13_2.libcutensor
      # cudaPackages_13_2.tensorrt
      openssl
      #cemu
      #dolphin-emu
      wine
      #capacities
      kubectl
      pods
      #galaxy-buds-client
      calibre
      #krita
    ];
  };

  services.tailscale = {
    enable = true;
    openFirewall = true;
    # Tailscale's own accept rule would bypass the interface port restriction.
    extraSetFlags = [ "--netfilter-mode=off" ];
  };
  networking.firewall.interfaces.tailscale0.allowedTCPPorts = [ 6768 ];
  networking.firewall.checkReversePath = "loose";

  # iPhone USB pairing for xtool. The laser-cutter xtool-studio module is unrelated.
  services.usbmuxd.enable = true;
  environment.systemPackages = [ pkgs.libimobiledevice ];

  system.stateVersion = "25.11";
}
