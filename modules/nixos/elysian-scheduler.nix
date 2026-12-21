# Declarative asymmetric scheduler, cpufreq, and RT-isolation profiles
# (`hardware.elysian.scheduler`, M6.10 / DAB-536).
{
  config,
  lib,
  pkgs,
  ...
}:

let
  cfg = config.hardware.elysian.scheduler;

  profileDefaults = {
    balanced = {
      governor = "schedutil";
      epp = "balance_performance";
      amdX3dMode = "auto";
      hfiEnable = true;
      easEnable = true;
      enableSchedExt = false;
    };
    latency = {
      governor = "performance";
      epp = "performance";
      amdX3dMode = "cache";
      hfiEnable = true;
      easEnable = false;
      enableSchedExt = false;
    };
    powersave = {
      governor = "powersave";
      epp = "power";
      amdX3dMode = "auto";
      hfiEnable = true;
      easEnable = true;
      enableSchedExt = false;
    };
    gaming-x3d = {
      governor = "schedutil";
      epp = "performance";
      amdX3dMode = "cache";
      hfiEnable = true;
      easEnable = false;
      enableSchedExt = false;
    };
    rt-isolated = {
      governor = "performance";
      epp = "performance";
      amdX3dMode = "frequency";
      hfiEnable = false;
      easEnable = false;
      enableSchedExt = false;
    };
    server-throughput = {
      governor = "performance";
      epp = "balance_performance";
      amdX3dMode = "frequency";
      hfiEnable = true;
      easEnable = false;
      enableSchedExt = false;
    };
  };

  defaults = profileDefaults.${cfg.profile};
  effectiveGovernor = if cfg.governor != null then cfg.governor else defaults.governor;
  effectiveEpp = if cfg.epp != null then cfg.epp else defaults.epp;
  effectiveX3d = if cfg.amdX3dMode != null then cfg.amdX3dMode else defaults.amdX3dMode;
  effectiveHfi = if cfg.hfiEnable != null then cfg.hfiEnable else defaults.hfiEnable;
  effectiveEas = if cfg.easEnable != null then cfg.easEnable else defaults.easEnable;
  effectiveSchedExt =
    if cfg.enableSchedExt != null then cfg.enableSchedExt else defaults.enableSchedExt;

  profileJson = {
    schema = "elysian-scheduler-profile/v1";
    profile = cfg.profile;
    governor = effectiveGovernor;
    epp = effectiveEpp;
    amdX3dMode = effectiveX3d;
    rtIsolatedCpus = cfg.rtIsolatedCpus;
    hfiEnable = effectiveHfi;
    easEnable = effectiveEas;
    enableSchedExt = effectiveSchedExt;
  };
in
{
  options.hardware.elysian.scheduler = {
    enable = lib.mkEnableOption "Elysian asymmetric scheduler and cpufreq profile management";

    profile = lib.mkOption {
      type = lib.types.enum [
        "balanced"
        "latency"
        "powersave"
        "gaming-x3d"
        "rt-isolated"
        "server-throughput"
      ];
      default = "balanced";
      description = "High-level asymmetric scheduler and energy profile.";
    };

    governor = lib.mkOption {
      type = lib.types.nullOr (
        lib.types.enum [
          "schedutil"
          "performance"
          "powersave"
          "conservative"
          "userspace"
        ]
      );
      default = null;
      description = "Optional cpufreq governor override; null inherits from profile.";
    };

    epp = lib.mkOption {
      type = lib.types.nullOr (
        lib.types.enum [
          "default"
          "performance"
          "balance_performance"
          "balance_power"
          "power"
        ]
      );
      default = null;
      description = "Optional CPPC/HWP Energy Performance Preference override.";
    };

    amdX3dMode = lib.mkOption {
      type = lib.types.nullOr (
        lib.types.enum [
          "auto"
          "cache"
          "frequency"
        ]
      );
      default = null;
      description = "AMD AMDI0101 3D V-Cache CCD preference mode.";
    };

    rtIsolatedCpus = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "8-15";
      description = "CPU range string isolated for hard-RT execution (isolcpus/nohz_full/rcu_nocbs).";
    };

    hfiEnable = lib.mkOption {
      type = lib.types.nullOr lib.types.bool;
      default = null;
      description = "Enable Intel/AMD Hardware Feedback Interface class hints.";
    };

    easEnable = lib.mkOption {
      type = lib.types.nullOr lib.types.bool;
      default = null;
      description = "Enable Energy-Aware Scheduling (big.LITTLE / hybrid energy model).";
    };

    enableSchedExt = lib.mkOption {
      type = lib.types.nullOr lib.types.bool;
      default = null;
      description = "Allow sched_ext BPF cpuperf scheduling on non-RT CPUs.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = cfg.profile != "rt-isolated" || (cfg.rtIsolatedCpus != null && cfg.rtIsolatedCpus != "");
        message = "hardware.elysian.scheduler.rtIsolatedCpus must be set when profile = \"rt-isolated\".";
      }
      {
        assertion = !(cfg.profile == "rt-isolated" && effectiveSchedExt);
        message = "hardware.elysian.scheduler.enableSchedExt cannot be true when profile = \"rt-isolated\".";
      }
      {
        assertion = !(cfg.profile == "rt-isolated" && effectiveGovernor != "performance");
        message = "hardware.elysian.scheduler requires governor = \"performance\" when profile = \"rt-isolated\".";
      }
      {
        assertion = !(cfg.profile == "rt-isolated" && effectiveHfi);
        message = "hardware.elysian.scheduler must mask HFI hints (hfiEnable = false) when profile = \"rt-isolated\".";
      }
      {
        assertion = !(cfg.profile == "rt-isolated" && effectiveEas);
        message = "hardware.elysian.scheduler must disable EAS (easEnable = false) when profile = \"rt-isolated\".";
      }
    ];

    boot.kernelParams =
      lib.optionals (cfg.rtIsolatedCpus != null && cfg.rtIsolatedCpus != "") [
        "isolcpus=managed_irq,domain,${cfg.rtIsolatedCpus}"
        "nohz_full=${cfg.rtIsolatedCpus}"
        "rcu_nocbs=${cfg.rtIsolatedCpus}"
      ]
      ++ lib.optional (effectiveX3d != "auto") "amd_x3d_vcache.x3d_mode=${effectiveX3d}";

    environment.etc."elysian/scheduler.json".source =
      pkgs.writeText "elysian-scheduler.json" (builtins.toJSON profileJson + "\n");
  };
}
