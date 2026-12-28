{
  config,
  pkgs,
  inputs,
  lib,
  ...
}:

{
  imports = [
    ./hardening.nix
    ./dns-over-tls.nix
    inputs.elymalloc.nixosModules.malloc
  ];

  nix.settings = {
    experimental-features = [
      "nix-command"
      "flakes"
    ];
    auto-optimise-store = true;
    substituters = [
      "https://cache.nixos.org"
      "https://nix-community.cachix.org"
      # Official NixOS CUDA team cache: serves the cudaSupport = true variants
      # (torch, triton, onnxruntime, ...) that cache.nixos.org never builds.
      # Replaces the retired cuda-maintainers.cachix.org (now 401s).
      "https://cache.nixos-cuda.org"
    ];
    trusted-public-keys = [
      "cache.nixos.org-1:6NCHdD59X431o0gWypbMrAURkbJ16ZPMQFGspcDShjY="
      "nix-community.cachix.org-1:mB9FSh9qf2dCimDSUo8Zy7bkq5CX+/rkCWyvRCYg3Fs="
      "cache.nixos-cuda.org:74DUi4Ye579gUqzH4ziL9IyiJBlDpMRn9MBN8oNan9M="
    ];
    system-features = [
      "kvm"
      "nixos-test"
      "benchmark"
      "big-parallel"
      "gccarch-znver3"
      "gccarch-znver5"
    ];
    # Restrict Nix daemon access to the @users group (excludes system services
    # that have no business evaluating Nix expressions).
    allowed-users = [ "@users" ];
  };

  nix.gc = {
    automatic = true;
    dates = "weekly";
    options = "--delete-older-than 30d";
  };

  nixpkgs.config.allowUnfree = true;
  nixpkgs.config.android_sdk.accept_license = true;

  time.timeZone = "America/Phoenix";
  i18n.defaultLocale = "en_US.UTF-8";

  security.rtkit.enable = true;

  #environment.memoryAllocator.provider = "libc";

  # Alternative allocators are injected via /etc/ld-nix.so.preload. Mozilla,
  # Chromium, and Electron apps are opted out in overlays/allocator-exclusions.nix
  # (and firejail --blacklist of that path in desktop-common.nix). Switching
  # this to graphene-hardened / graphene-hardened-light does not need more
  # package wraps; C mimalloc is the one that currently SIGSEGV/SIGTRAPs Edge
  # and Electron, while graphene survived the same smoke tests.
  # `"elymalloc"` is ElyMalloc (NixOS enum values are lowercase, like jemalloc).
  environment.memoryAllocator.provider = "elymalloc";

  # Mount-namespace helper used by the Electron and Mullvad wraps
  # (allocator-exclusions.nix). Needs CAP_SYS_ADMIN so it can unshare a
  # mount ns without a user ns - bwrap's user ns makes /run/mullvad-vpn
  # look unowned and the GUI refuses to connect.
  security.wrappers.hide-system-malloc = {
    source = "${pkgs.hide-system-malloc-exec}/bin/hide-system-malloc";
    owner = "root";
    group = "root";
    capabilities = "cap_sys_admin+ep";
  };

  programs = {
    nix-ld = {
      enable = true;
      # Swift.org toolchains and the xtool AppImage. curl stays off this list
      # because xtool bundles an older OpenSSL than Nix curl.
      libraries = with pkgs; [
        ncurses
        sqlite
        libxml2
        icu
        xz
        bzip2
        libedit
        gmp
        e2fsprogs
        krb5
        keyutils
        stdenv.cc.cc.lib
        zlib
      ];
    };
    # The one SSH agent (SSH_AUTH_SOCK). Turn off if a host switches to
    # Bitwarden's agent (bitwarden.sshAgent in Home Manager).
    ssh.startAgent = lib.mkDefault true;
    direnv.enable = true;
    nh.enable = true;
    git = {
      enable = true;
      lfs.enable = true;
    };
  };

  environment.systemPackages = with pkgs; [
    vim
    wget
    curl
    git
    htop
    ripgrep
    nix-index
    sbctl
    mullvad-vpn
    exfatprogs
    exfat
    ntfs3g
    e2fsprogs
    zfs-prune-snapshots
    nix-output-monitor
    vulnix
    inspec
    brush
    valgrind
  ];

  boot.loader.grub.memtest86.enable = true;

  # Modules with no legitimate use on a desktop workstation; reduces kernel
  # attack surface for amateur radio and obscure/legacy filesystems.
  boot.blacklistedKernelModules = [
    "ax25"
    "netrom"
    "rose"

    "adfs"
    "affs"
    "bfs"
    "befs"
    "cramfs"
    "efs"
    "erofs"
    "exofs"
    "freevxfs"
    "f2fs"
    "hfs"
    "hpfs"
    "jfs"
    "minix"
    "nilfs2"
    "ntfs"
    "omfs"
    "qnx4"
    "qnx6"
    "sysv"
    "ufs"
  ];

  services.openssh = {
    enable = true;
    settings = {
      PermitRootLogin = "prohibit-password";
      PasswordAuthentication = false;
      # PasswordAuthentication=false alone still leaves the PAM
      # keyboard-interactive path open to password guessing; close it too.
      KbdInteractiveAuthentication = false;
      X11Forwarding = true;
    };
    ports = [ 42069 ];
  };

  services.smartd.enable = true;
  services.logrotate.enable = true;

  services.postgresql = {
    enable = true;
    package = pkgs.postgresql;
    # Loopback only; enableTCPIP would listen on every address.
    settings.listen_addresses = lib.mkForce "localhost";
    # The Unix socket checks the OS user (luluco may also act as postgres).
    # Loopback TCP stays trust: coda-rust's tests connect as
    # postgresql://postgres@127.0.0.1 with no password.
    identMap = ''
      superusers postgres postgres
      superusers root     postgres
      superusers luluco   postgres
      superusers luluco   luluco
    '';
    authentication = lib.mkOverride 10 ''
      local all all peer map=superusers
      host all all 127.0.0.1/32 trust
      host all all ::1/128 trust
    '';
    # Metasploit's database, owned by its own role instead of postgres.
    ensureDatabases = [ "msf" ];
    ensureUsers = [
      {
        name = "msf";
        ensureDBOwnership = true;
      }
    ];
  };

  services.jellyfin.enable = true;

  users.defaultUserShell = pkgs.brush;

  # Register brush in /etc/shells so pkexec and pam_shells accept the default login shell.
  environment.shells = [ pkgs.brush ];

  # Root keeps a POSIX shell so a broken brush build cannot lock out rescue
  # and `sudo -i` logins.
  users.users.root.shell = pkgs.bashInteractive;

  power.ups = {
    enable = true;
    mode = "standalone";

    ups.cyberpower = {
      driver = "usbhid-ups";
      port = "auto";
      description = "CP1500 AVR UPS";
      directives = [
        "vendorid = 0764"
        "productid = 0601"
        "product = CP1500PFCLCDa"
      ];
      maxStartDelay = null;
    };

    upsd.listen = [
      {
        address = "127.0.0.1";
        port = 3493;
      }
      {
        address = "::1";
        port = 3493;
      }
    ];

    users.upsmon = {
      # Root-only, outside the world-readable store; generated on first start
      # by nut-upsmon-password below.
      passwordFile = "/var/lib/nut/upsmon.password";
      upsmon = "primary";
    };

    upsmon = {
      monitor.cyberpower = {
        system = "cyberpower@localhost";
        powerValue = 1;
        user = "upsmon";
        type = "primary";
      };
      settings = {
        MINSUPPLIES = 1;
        SHUTDOWNCMD = "\"${pkgs.systemd}/bin/shutdown -h 0\"";
        POLLFREQ = 5;
        POLLFREQALERT = 5;
        HOSTSYNC = 15;
        DEADTIME = 15;
        RBWARNTIME = 43200;
        NOCOMMWARNTIME = 300;
        FINALDELAY = 5;
      };
    };
  };

  # upsd and upsmon only talk to each other over loopback, so the password
  # needs no human; create it once and keep it across boots.
  systemd.services.nut-upsmon-password = {
    description = "Generate the NUT upsmon password";
    before = [
      "upsd.service"
      "upsmon.service"
    ];
    requiredBy = [
      "upsd.service"
      "upsmon.service"
    ];
    unitConfig.ConditionPathExists = "!/var/lib/nut/upsmon.password";
    serviceConfig = {
      Type = "oneshot";
      UMask = "0077";
    };
    script = ''
      mkdir -p /var/lib/nut
      ${pkgs.openssl}/bin/openssl rand -hex 24 > /var/lib/nut/upsmon.password.tmp
      mv /var/lib/nut/upsmon.password.tmp /var/lib/nut/upsmon.password
    '';
  };

  users = {
    users.nut = {
      isSystemUser = true;
      group = "nut";
      home = "/var/lib/nut";
      createHome = true;
    };
    groups.nut = { };
  };

  virtualisation = {
    waydroid.enable = true;
    #incus = {
    #  enable = true;
    #  ui.enable = true;
    #};
    lxc = {
      enable = true;
      lxcfs.enable = true;
    };
    docker = {
      enable = true;
      # overlay2 on top of a single ZFS dataset (supported since OpenZFS 2.2).
      # The zfs driver created one dataset per image layer and container,
      # flooding `zfs list` with hundreds of entries.
      storageDriver = "overlay2";
      # rootless = {
      #   enable = true;
      #   setSocketVariable = true;
      # };
    };
  };

  home-manager = {
    useGlobalPkgs = true;
    useUserPackages = true;
    backupFileExtension = "hm-backup";
    extraSpecialArgs = { inherit inputs; };
    sharedModules = [ inputs.plasma-manager.homeModules.plasma-manager ];
  };
}
