{
  description = "Local-only VODKA dev shell (kept in .nix/, excluded via .git/info/exclude). Canonical copy: ~/code/nixos/overlays/vodka/dev-flake.nix";
  inputs.nixpkgs.url = "git+https://github.com/nixos/nixpkgs.git?ref=nixos-unstable&shallow=1";
  outputs =
    { nixpkgs, ... }:
    let
      system = "x86_64-linux";
      pkgs = import nixpkgs { inherit system; };
      llvm = pkgs.llvmPackages;
      # Only the MSVC-flavoured LLVM drivers cargo-xwin needs, so unwrapped
      # clang/cpp don't shadow the stdenv compiler used for the native launcher.
      msvcTools = pkgs.runCommand "vodka-msvc-tools" { } ''
        mkdir -p $out/bin
        ln -s ${llvm.clang-unwrapped}/bin/clang-cl $out/bin/clang-cl
        ln -s ${llvm.llvm}/bin/llvm-lib $out/bin/llvm-lib
        ln -s ${llvm.lld}/bin/lld-link $out/bin/lld-link
      '';
    in
    {
      devShells.${system}.default = pkgs.mkShell {
        packages = with pkgs; [
          rustup
          cargo-xwin
          msvcTools
          directx-shader-compiler
          nodejs_24
          pnpm_11
          pkg-config
          python3
          shellcheck
          cabextract
          curl
          jq
          git
        ];
        buildInputs = with pkgs; [
          gtk3
          webkitgtk_4_1
          libsoup_3
          glib
          glib-networking
          cairo
          pango
          gdk-pixbuf
          atk
          dbus
          openssl
          librsvg
          xdotool
          libayatana-appindicator
        ];
        DXC = "${pkgs.directx-shader-compiler}/bin/dxc";
        shellHook = ''
          echo "VODKA dev shell: bash linux/build.sh (Windows core) | bash linux/build-native.sh (launcher) | run builds inside vodka-fhs"
        '';
      };
    };
}
