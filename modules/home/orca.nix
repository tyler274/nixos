{
  config,
  lib,
  pkgs,
  inputs,
  ...
}:
let
  upstreamPkgs = import inputs.nixpkgs {
    system = pkgs.stdenv.hostPlatform.system;
    config.allowUnfree = true;
  };
  # nixpkgs' cargo-setup-hook forces system libs (AWS_LC_SYS_USE_SYSTEM=1,
  # zstd, ...), but codex's aws-lc-sys 0.45.0 finds no usable system AWS-LC
  # (only openssl's headers). Build the bundled C deps instead. Drop once
  # nixpkgs' codex builds again.
  codex = upstreamPkgs.codex.overrideAttrs { dontCargoUseSystemLibs = true; };
  # gemini-cli-bin is gone: nixpkgs warns that unpaid / Google AI Pro/Ultra
  # accounts were cut over to Antigravity CLI (`agy`) on 2026-06-18.
  # antigravity-acp stays; it is the ACP server, not the deprecated CLI.
  agentPackages = [
    codex
    upstreamPkgs.claude-code
    upstreamPkgs.antigravity-cli
    upstreamPkgs.antigravity-acp
  ];
  host = {
    package = upstreamPkgs.callPackage ../../packages/orca-ide { };
    profile = "${config.xdg.dataHome}/orca-server";
    port = 6768;
  };
in
{
  home.packages = [
    host.package
    (pkgs.writeShellScriptBin "orca-server" ''
      export ORCA_USER_DATA_PATH=${lib.escapeShellArg host.profile}
      exec ${host.package}/bin/orca-ide "$@"
    '')
    (pkgs.writeShellScriptBin "orca-server-pair" ''
      set -euo pipefail
      has_pairing_addr=0
      for arg in "$@"; do
        case "$arg" in
          --pairing-address|--pairing-address=*) has_pairing_addr=1 ;;
        esac
      done
      extra_args=()
      if [ "$has_pairing_addr" -eq 0 ]; then
        addr="$(tailscale ip -4 | head -n1)"
        if [ -z "$addr" ]; then
          echo "Tailscale IPv4 address not found; is tailscale connected?" >&2
          exit 1
        fi
        extra_args=(--pairing-address "$addr")
      fi
      systemctl --user stop orca-serve.service
      trap 'systemctl --user start orca-serve.service' EXIT
      export ORCA_USER_DATA_PATH=${lib.escapeShellArg host.profile}
      ${host.package}/bin/orca-ide serve --port ${toString host.port} "''${extra_args[@]}" "$@" || true
    '')
  ] ++ agentPackages;

  systemd.user.services.orca-serve = {
    Unit = {
      Description = "Orca agent server";
      StartLimitIntervalSec = 900;
      StartLimitBurst = 5;
    };
    Service = {
      Type = "simple";
      ExecStart = "${host.package}/bin/orca-ide serve --supervise --no-pairing --port ${toString host.port}";
      Environment = [
        "ORCA_USER_DATA_PATH=${host.profile}"
        "PATH=${lib.makeBinPath agentPackages}:${config.home.profileDirectory}/bin:${config.home.homeDirectory}/.nix-profile/bin:${config.home.homeDirectory}/.local/bin:/run/current-system/sw/bin:/usr/bin:/bin"
      ];
      Restart = "on-failure";
      RestartSec = 10;
      TimeoutStopSec = 90;
      # The AppImage's bwrap is the main PID. Stop its server children too;
      # Orca's persistent terminal daemon lives in a separate user scope.
      KillMode = "control-group";
      UMask = "0077";
    };
    Install.WantedBy = [ "default.target" ];
  };
}
