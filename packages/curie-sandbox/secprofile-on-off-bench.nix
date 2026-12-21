# ON-vs-OFF M7.9/M8.6 security-profile overhead benchmark
# (`.#curie-secprofile-on-off-bench`, DAB-632).
{
  pkgs,
}:

let
  pyLib = pkgs.runCommand "curie-secprofile-on-off-bench-pylib" { } ''
    mkdir -p $out
    cp ${./curie_secprofile_on_off_bench.py} $out/curie_secprofile_on_off_bench.py
  '';

  runner = pkgs.writeShellScriptBin "curie-secprofile-on-off-bench" ''
    exec ${pkgs.python3}/bin/python3 -B ${pyLib}/curie_secprofile_on_off_bench.py "$@"
  '';
in
{
  curie-secprofile-on-off-bench = runner;
  curie-secprofile-on-off-bench-pylib = pyLib;
}
