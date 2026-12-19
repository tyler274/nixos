# Automated QEMU + OVMF Live-USB & ZFS Installer Oracle (DAB-457 / M6.9e).
{
  lib,
  pkgs,
  cyreneZfsProvision,
}:

pkgs.stdenvNoCC.mkDerivation {
  pname = "curie-live-usb-oracle";
  version = "0.1.0";

  src = ./.;
  dontBuild = true;

  nativeCheckInputs = [
    pkgs.python3
    cyreneZfsProvision
  ];
  doCheck = true;

  checkPhase = ''
    runHook preCheck
    python3 -B -m unittest test_live_usb_oracle.py -v
    runHook postCheck
  '';

  installPhase = ''
    runHook preInstall
    install -d "$out/share/curie-live-usb-oracle" "$out/bin"
    install -m 0755 curie_live_usb_oracle.py "$out/share/curie-live-usb-oracle/curie_live_usb_oracle.py"
    cat > "$out/bin/curie-live-usb-oracle" <<EOF
#!${pkgs.runtimeShell}
export PATH="${
      lib.makeBinPath [
        cyreneZfsProvision
        pkgs.qemu_kvm
        pkgs.coreutils
        pkgs.python3
      ]
    }:\$PATH"
export OVMF_CODE_PATH="\''${OVMF_CODE_PATH:-${pkgs.OVMFFull.fd}/FV/OVMF_CODE.fd}"
export OVMF_VARS_PATH="\''${OVMF_VARS_PATH:-${pkgs.OVMFFull.fd}/FV/OVMF_VARS.fd}"
exec ${pkgs.python3}/bin/python3 -B $out/share/curie-live-usb-oracle/curie_live_usb_oracle.py "\$@"
EOF
    chmod 0755 "$out/bin/curie-live-usb-oracle"
    runHook postInstall
  '';

  meta = {
    description = "Automated QEMU + OVMF Live-USB and ZFS installer oracle";
    license = lib.licenses.mit;
    mainProgram = "curie-live-usb-oracle";
    platforms = lib.platforms.linux;
  };
}
