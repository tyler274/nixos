# OpenAI Codex CLI from the official prebuilt Linux musl package bundle
# (codex-package-{x86_64,aarch64}-unknown-linux-musl.tar.gz).
#
# The main CLI and companion helpers (codex, codex-code-mode-host,
# codex-exec-server, rg, bwrap) are statically linked musl binaries.
# Only codex-resources/voice/bin/codex-voice-host is dynamically linked
# against glibc and its bundled $ORIGIN/../lib GStreamer/Opus libraries,
# so we disable generic ELF patching and set only its interpreter.
{
  lib,
  stdenv,
  fetchurl,
  patchelf,
}:

let
  sources = lib.importJSON ./sources.json;
  platform = stdenv.hostPlatform.system;
  source = sources.sources.${platform} or (throw "codex: unsupported platform ${platform}");
in
stdenv.mkDerivation {
  pname = "codex";
  inherit (sources) version;

  src = fetchurl {
    inherit (source) url hash;
  };

  sourceRoot = ".";

  nativeBuildInputs = [ patchelf ];

  dontConfigure = true;
  dontBuild = true;
  dontPatchELF = true;

  installPhase = ''
    runHook preInstall
    mkdir -p "$out"
    cp -a bin codex-package.json codex-path codex-resources "$out/"
    chmod +x "$out/bin/"* "$out/codex-path/rg" "$out/codex-resources/bwrap"
    runHook postInstall
  '';

  postFixup = ''
    voice_host="$out/codex-resources/voice/bin/codex-voice-host"
    if [ -f "$voice_host" ]; then
      chmod +x "$voice_host"
      patchelf --set-interpreter "$(cat "$NIX_CC/nix-support/dynamic-linker")" "$voice_host"
    fi
  '';

  meta = {
    description = "OpenAI Codex CLI (official prebuilt musl bundle)";
    homepage = "https://github.com/openai/codex";
    license = lib.licenses.asl20;
    sourceProvenance = [ lib.sourceTypes.binaryNativeCode ];
    platforms = [
      "x86_64-linux"
      "aarch64-linux"
    ];
    mainProgram = "codex";
  };
}
