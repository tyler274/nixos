# Offline AI LiveUSB assistant module for Elysia / Cyrene (DAB-618, M6.9f).
#
# Provides pure-Rust `elysian-mcp-nixos-offline` option indexing, fail-closed
# serial/WWN installer guards (DAB-526), and optional WCAG AAA / speech / BRLTTY
# accessibility tooling with zero Ollama or C++ core dependencies.
{
  config,
  lib,
  pkgs,
  ...
}:

let
  cfg = config.services.elysianLiveIsoAi;
in
{
  options.services.elysianLiveIsoAi = {
    enable = lib.mkEnableOption "offline AI LiveUSB assistant and option indexer (zero Ollama/C++ core deps)";

    offlineMcp = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = ''
          Enable pure-Rust `elysian-mcp-nixos-offline` JSON-RPC option query
          tooling inside the LiveUSB environment.
        '';
      };
    };

    accessibility = {
      wcagAaa = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = ''
          Enable WCAG AAA (>= 7:1) high-contrast console/TUI palette defaults.
        '';
      };

      speech = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = ''
          Enable screen-reader / speech-dispatcher cue hooks inside the LiveUSB environment.
        '';
      };

      brltty = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = ''
          Enable BRLTTY Braille display daemon support for the LiveUSB installer.
        '';
      };
    };

    installGuard = {
      requireSerialAndWwn = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = ''
          Fail closed in the installer FSM unless the operator confirms exact
          target disk serial and WWN identifiers alongside the plan digest.
        '';
      };

      allowUnsafeOverride = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = ''
          Explicit opt-in required to relax `installGuard.requireSerialAndWwn`.
        '';
      };
    };

    allowOllama = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = ''
        Must remain `false` for the zero-Ollama/C++ core LiveUSB AI profile.
      '';
    };

    useSprout = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = ''
        Optional PhiLia093/Sprout staging hint (never overrides `cyrene.boot.useSprout`).
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = !cfg.allowOllama;
        message = "services.elysianLiveIsoAi forbids Ollama/C++ core dependencies in the offline LiveUSB AI profile.";
      }
      {
        assertion = cfg.installGuard.requireSerialAndWwn || cfg.installGuard.allowUnsafeOverride;
        message = "services.elysianLiveIsoAi.installGuard.requireSerialAndWwn must stay true unless allowUnsafeOverride = true.";
      }
    ];

    environment.variables = {
      ELYSIAN_LIVE_AI_OFFLINE_MCP = if cfg.offlineMcp.enable then "1" else "0";
      ELYSIAN_LIVE_AI_WCAG_AAA = if cfg.accessibility.wcagAaa then "1" else "0";
      ELYSIAN_LIVE_AI_SPEECH = if cfg.accessibility.speech then "1" else "0";
      ELYSIAN_LIVE_AI_BRLTTY = if cfg.accessibility.brltty then "1" else "0";
      ELYSIAN_INSTALL_REQUIRE_SERIAL_WWN = if cfg.installGuard.requireSerialAndWwn then "1" else "0";
    };

    services.brltty.enable = lib.mkIf cfg.accessibility.brltty (lib.mkDefault true);
    services.speechd.enable = lib.mkIf cfg.accessibility.speech (lib.mkDefault true);

    environment.systemPackages = lib.optionals cfg.accessibility.speech [
      pkgs.espeak-ng
    ];
  };
}
