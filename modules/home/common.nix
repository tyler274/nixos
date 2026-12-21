{
  config,
  pkgs,
  lib,
  ...
}:

let
  # Fallback to Bitwarden's SSH agent socket when SSH_AUTH_SOCK is unset or stale
  # (for example, inside non-interactive shells or automated tools).
  gitSshKeygenBitwarden = pkgs.writeShellScriptBin "git-ssh-keygen-bitwarden" ''
    if [ -z "''${SSH_AUTH_SOCK:-}" ] || [ ! -S "''${SSH_AUTH_SOCK}" ]; then
      if [ -S "$HOME/.bitwarden-ssh-agent.sock" ]; then
        export SSH_AUTH_SOCK="$HOME/.bitwarden-ssh-agent.sock"
      fi
    fi
    exec ${pkgs.openssh}/bin/ssh-keygen "$@"
  '';
in
{
  home.username = "luluco";
  home.homeDirectory = "/home/luluco";

  programs.home-manager.enable = true;

  home.packages = with pkgs; [
    vscode-json-languageserver
    p7zip
    wireguard-tools
    smartmontools
    dmidecode
    pciutils
    usbutils
    sanoid
    pv
    mbuffer
    lzop
    zstd
    httm
    hydra-check
    aha
    lm_sensors
    gh
    fastfetch
    vulkan-loader

    # Nix language tooling, available on every host so the Cursor/VS Code
    # Nix IDE extension (see .vscode/settings.json) can launch the LSP and
    # format on save regardless of whether the desktop module is imported.
    nixd
    nixfmt
    nil

    # MCP server exposing NixOS package/option search to AI assistants.
    # Cursor is wired in .cursor/mcp.json. On the Mac, hosts/macbook/home.nix
    # also writes ~/.cursor/mcp.json with the store path of this package.
    mcp-nixos
  ];

  programs.bash = {
    enable = true;
    enableCompletion = true;
    historyControl = [
      "ignoredups"
      "erasedups"
    ];
    shellAliases = {
      ll = "ls -alh";
      la = "ls -A";
      ".." = "cd ..";
      "..." = "cd ../..";
      nrs = "sudo nixos-rebuild switch --flake ~/code/nixos#$(hostname)";
      nrl = "sudo nixos-rebuild switch --flake ~/code/nixos";
      nfu = "nix flake update --flake ~/code/nixos";
    };
    bashrcExtra = ''
      # home-manager's activation service (hm-setup-env) runs bash -el (login +
      # errexit). As a login shell it sources .bashrc via .bash_profile. The
      # auto-generated "[[ $- == *i* ]] || return" guard below returns $? of the
      # failed test (1) which under set -e kills the whole activation before a
      # single step runs. Placing our own guard first with an explicit "return 0"
      # ensures non-interactive callers exit .bashrc cleanly.
      [[ $- == *i* ]] || return 0

      source ${pkgs.nix-index}/etc/profile.d/command-not-found.sh 2>/dev/null || true
    '';
  };

  programs.htop.enable = true;

  programs.git = {
    enable = true;
    signing = {
      format = "ssh";
      key = "~/.ssh/id_ed25519.pub";
      signByDefault = true;
    };
    lfs.enable = false;
    settings = {
      user = {
        name = "Tyler Port";
        # GitHub noreply address: pushes are rejected (GH007) when commits
        # carry the real email while GitHub's email privacy is enabled.
        email = "4147075+tyler274@users.noreply.github.com";
      };
      gpg.ssh = {
        program = "${gitSshKeygenBitwarden}/bin/git-ssh-keygen-bitwarden";
        allowedSignersFile = "~/.ssh/allowed_signers";
      };
      tag.gpgSign = true;
      init.defaultBranch = "main";
      pull.rebase = true;
      push.autoSetupRemote = true;
      rerere.enabled = true;
      core = {
        autocrlf = false;
        editor = "vim";
      };
      diff.colorMoved = "default";
      merge.conflictstyle = "zdiff3";
    };
  };

  home.file.".ssh/allowed_signers".text = ''
    4147075+tyler274@users.noreply.github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGrRFYG3kN1QpM3wReZrLNlOxxD8xAfkJghEBAzU6iym luluco@cyrene
  '';

  programs.direnv = {
    enable = true;
    enableBashIntegration = true;
    nix-direnv.enable = true;
  };
  
  programs.ssh = {
    enable = true;
    enableDefaultConfig = false;
    settings = {
      "*" = {
        AddKeysToAgent = "yes";
        ControlMaster = "auto";
        ControlPath = "~/.ssh/master-%r@%n:%p";
        ControlPersist = "10m";
      };
      # ssh_config is first-match-wins per option, so keep the specific host
      # block ahead of the "*" catch-all in the generated file.
      "github.com" = lib.hm.dag.entryBefore [ "*" ] {
        User = "git";
        IdentityFile = lib.mkDefault "~/.ssh/id_ed25519";
        IdentitiesOnly = "yes";
      };
      # Cyrene's agent sandbox (hosts/cyrene/coda-sandbox.nix). Its own
      # key, and nothing of the host's forwarded into the container.
      "coda-agent mole-agent" = lib.hm.dag.entryBefore [ "*" ] {
        HostName = "10.233.1.2";
        User = "agent";
        IdentityFile = "~/.ssh/coda-agent";
        IdentitiesOnly = "yes";
        ForwardAgent = "no";
        ForwardX11 = "no";
        AddKeysToAgent = "no";
        ControlMaster = "no";
      };
      # coda-rust's forges and mirrors, on the key kept for them alone.
      "codeberg.org gitlab.com gitea.com gitcode.com bitbucket.org codefloe.com framagit.org bolha.dev" =
        lib.hm.dag.entryBefore [ "*" ] {
          User = "git";
          IdentityFile = "~/.ssh/id_ed25519_coda_mirrors_20261121";
          IdentitiesOnly = "yes";
          AddKeysToAgent = "no";
        };
    };
  };

  # home-manager symlinks ~/.ssh/config into the Nix store (owned by nobody,
  # mode 0444). Inside VSCode/Cursor's FHS user-namespace sandbox the kernel
  # remaps store UIDs to nobody, so OpenSSH rejects the file as "Bad owner."
  # The activation script below replaces the symlink with a real 0600 copy
  # after every switch so SSH is happy inside and outside sandboxes.
  # See: https://github.com/nix-community/home-manager/issues/322
  home.file.".ssh/config".force = true;
  home.activation.fixSshConfigPermissions =
    lib.hm.dag.entryAfter [ "linkGeneration" ] ''
      run install -d -m 0700 "$HOME/.ssh"
      if [ -L "$HOME/.ssh/config" ]; then
        src="$(readlink -f "$HOME/.ssh/config")"
        run rm -f "$HOME/.ssh/config"
        run install -m 0600 "$src" "$HOME/.ssh/config"
      fi
    '';

  programs.starship = {
    enable = true;
    enableBashIntegration = true;
    settings = {
      add_newline = true;
      character = {
        success_symbol = "[❯](bold green)";
        error_symbol = "[❯](bold red)";
      };
      nix_shell = {
        disabled = false;
        symbol = " ";
      };
      rust.symbol = " ";
      git_branch.symbol = " ";
    };
  };

  home.sessionVariables = {
    EDITOR = "vim";
    VISUAL = "vim";
    RUSTUP_HOME = "${config.home.homeDirectory}/.rustup";
    CARGO_HOME = "${config.home.homeDirectory}/.cargo";
    CC_LD = "mold";
    CXX_LD = "mold";
  };

  home.sessionPath = [
    "${config.home.homeDirectory}/.cargo/bin"
    "${config.home.homeDirectory}/.local/bin"
  ];

  xdg = {
    enable = true;
    userDirs = {
      enable = true;
      createDirectories = true;
      setSessionVariables = true;
      desktop = "${config.home.homeDirectory}/Desktop";
      documents = "${config.home.homeDirectory}/Documents";
      download = "${config.home.homeDirectory}/Downloads";
      music = "${config.home.homeDirectory}/Music";
      pictures = "${config.home.homeDirectory}/Pictures";
      publicShare = "${config.home.homeDirectory}/Public";
      templates = "${config.home.homeDirectory}/Templates";
      videos = "${config.home.homeDirectory}/Videos";
    };
  };
}
