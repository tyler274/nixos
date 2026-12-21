# Elysia zswap and anonymous-page reclaim benchmark (`.#curie-zswap-bench`, DAB-632).
{
  pkgs,
}:

let
  pyLib = pkgs.runCommand "curie-zswap-bench-pylib" { } ''
    mkdir -p $out
    cp ${./curie_zswap_bench.py} $out/curie_zswap_bench.py
  '';

  runner = pkgs.writeShellScriptBin "curie-zswap-bench" ''
    exec ${pkgs.python3}/bin/python3 -B ${pyLib}/curie_zswap_bench.py "$@"
  '';
in
{
  curie-zswap-bench = runner;
  curie-zswap-bench-pylib = pyLib;
}
