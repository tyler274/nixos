# NV Broadcast (overlays/nvbroadcast): AI virtual camera and microphone
# effects. The app itself is a GTK4 application; the virtual camera output
# needs the v4l2loopback kernel module, and the virtual microphone needs
# PipeWire (pw-loopback).
{
  config,
  lib,
  pkgs,
  ...
}:

let
  cfg = config.programs.nvbroadcast;
  inherit (lib)
    mkEnableOption
    mkIf
    mkOption
    mkPackageOption
    types
    ;
in
{
  options.programs.nvbroadcast = {
    enable = mkEnableOption "NV Broadcast, an AI virtual camera and microphone app";

    package = mkPackageOption pkgs "nvbroadcast" { };

    v4l2loopback = {
      enable = mkOption {
        type = types.bool;
        default = true;
        description = ''
          Load and configure v4l2loopback so the app can write its virtual
          camera to a loopback video device.
        '';
      };

      configureModule = mkOption {
        type = types.bool;
        default = true;
        description = ''
          Whether this module writes the v4l2loopback `options` line.

          Turn this off when another module (for example OBS's virtual camera)
          also configures v4l2loopback: modprobe combines all `options` lines
          for one module, so the device numbers then collide. Declare one
          combined line with `boot.extraModprobeConfig` instead.
        '';
      };

      videoNr = mkOption {
        type = types.ints.unsigned;
        default = 10;
        example = 42;
        description = ''
          Video device number for the virtual camera (`/dev/video<videoNr>`).
        '';
      };

      cardLabel = mkOption {
        type = types.str;
        default = "NVbroadcast";
        description = ''
          Label of the virtual camera device, as it appears to other apps.
        '';
      };
    };
  };

  config = mkIf cfg.enable {
    environment.systemPackages = [ cfg.package ];

    boot = mkIf cfg.v4l2loopback.enable {
      extraModulePackages = [ config.boot.kernelPackages.v4l2loopback ];
      kernelModules = [ "v4l2loopback" ];
      # Matches upstream's installer defaults (install.sh step 2/7).
      extraModprobeConfig = lib.mkIf cfg.v4l2loopback.configureModule ''
        options v4l2loopback devices=1 video_nr=${toString cfg.v4l2loopback.videoNr} card_label="${
          lib.escape [ "\\" "\"" ] cfg.v4l2loopback.cardLabel
        }" exclusive_caps=1 max_buffers=4
      '';
    };
  };
}
