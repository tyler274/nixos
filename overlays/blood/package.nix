# Blood compiler from the official prebuilt Linux release tarballs
# (blood-<ver>-linux-{x86_64,arm64}.tar.gz).
#
# Both `blood` and `blood-dev` only depend on glibc, and `std-store/` holds
# precompiled `.a` archives and `libblood_rt_dev-*.so` loaded relative to
# `/proc/self/exe`. We disable generic ELF patching and stripping so the
# std-store is untouched, patch only the interpreter on `blood` and
# `blood-dev`, and wrap `$out/bin/*` with Clang and LLD (`wasm-ld`) on PATH
# via `--suffix` so users can still override with `BLOOD_CC` or their shell.
{
  lib,
  stdenv,
  fetchurl,
  patchelf,
  makeWrapper,
  clang,
  lld,
}:

let
  sources = lib.importJSON ./sources.json;
  platform = stdenv.hostPlatform.system;
  source = sources.sources.${platform} or (throw "blood: unsupported platform ${platform}");
  runtimePath = lib.makeBinPath [
    clang
    lld
  ];
in
stdenv.mkDerivation {
  pname = "blood";
  inherit (sources) version;

  src = fetchurl {
    inherit (source) url hash;
  };

  sourceRoot = ".";

  nativeBuildInputs = [
    patchelf
    makeWrapper
  ];

  dontConfigure = true;
  dontBuild = true;
  dontPatchELF = true;
  dontStrip = true;

  installPhase = ''
    runHook preInstall
    mkdir -p "$out/libexec/blood" "$out/bin" "$out/share"
    cp -a blood blood-dev std-store share LICENSE README.md THIRD-PARTY-NOTICES.md UNICODE-LICENSE.txt "$out/libexec/blood/"
    chmod +x "$out/libexec/blood/blood" "$out/libexec/blood/blood-dev"
    ln -s "$out/libexec/blood/share" "$out/share/blood"
    makeWrapper "$out/libexec/blood/blood" "$out/bin/blood" \
      --suffix PATH : "${runtimePath}"
    makeWrapper "$out/libexec/blood/blood-dev" "$out/bin/blood-dev" \
      --suffix PATH : "${runtimePath}"
    runHook postInstall
  '';

  postFixup = ''
    interp="$(cat "$NIX_CC/nix-support/dynamic-linker")"
    patchelf --set-interpreter "$interp" "$out/libexec/blood/blood"
    patchelf --set-interpreter "$interp" "$out/libexec/blood/blood-dev"
  '';

  doInstallCheck = true;
  installCheckPhase = ''
    runHook preInstallCheck
    "$out/bin/blood" --version | grep -F "blood ${sources.version}"
    test -s "$out/libexec/blood/std-store/sysroot.k2"
    test -s "$out/share/blood/skill/SKILL.md"
    runHook postInstallCheck
  '';

  meta = {
    description = "Blood compiler, standard library store, guides, and agent skill (official prebuilt release)";
    homepage = "https://github.com/anomalyco/blood";
    license = lib.licenses.mit;
    sourceProvenance = [ lib.sourceTypes.binaryNativeCode ];
    platforms = [
      "x86_64-linux"
      "aarch64-linux"
    ];
    mainProgram = "blood";
  };
}
