# Declarative, plan-first ZFS & multi-pool storage provisioner (M6.9b / M6.9c).
{
  lib,
  pkgs,
}:

pkgs.stdenvNoCC.mkDerivation {
  pname = "cyrene-zfs-provision";
  version = "0.1.0";

  src = ./.;
  dontBuild = true;

  nativeCheckInputs = [ pkgs.python3 ];
  doCheck = true;

  checkPhase = ''
    runHook preCheck
    python3 -B -m unittest test_provisioner.py -v
    runHook postCheck
  '';

  installPhase = ''
    runHook preInstall
    install -d "$out/share/cyrene-zfs-provision" "$out/bin"
    install -m 0755 provisioner.py "$out/share/cyrene-zfs-provision/provisioner.py"
    cat > "$out/bin/cyrene-zfs-provision" <<EOF
#!${pkgs.runtimeShell}
exec ${pkgs.python3}/bin/python3 -B $out/share/cyrene-zfs-provision/provisioner.py "\$@"
EOF
    chmod 0755 "$out/bin/cyrene-zfs-provision"
    runHook postInstall
  '';

  meta = {
    description = "Declarative, plan-first ZFS & multi-pool storage provisioner with deadlock-free swap";
    license = lib.licenses.mit;
    mainProgram = "cyrene-zfs-provision";
    platforms = lib.platforms.linux;
  };
}
