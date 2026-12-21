# Bambu Studio on nixos-unstable is 02.08.00.50; nixos-26.05 is still
# 02.05.00.67. This overlay:
#   1. Fetches upstream v02.09.02.65
#      (https://github.com/bambulab/BambuStudio/releases/tag/v02.09.02.65)
#   2. Replaces nixpkgs' packaging patches, which do not apply on that tag
#      (webkit insert point moved, DeviceWeb node hashes/BOM changed, several
#      cmake_minimum_required lines already bumped, no-cereal.patch is corrupt)
#   3. Keeps hardened mimalloc: null LayeredNozzleGroupResult derefs, mixed
#      tbbmalloc, and the wxMediaCtrl3 paint-thread race.
#   4. Builds the device_page Vite bundle offline (fetchPnpmDeps + pnpm 10)
#      and copies it into resources/web/device_page/dist before CMake
#      configure, so Filament Management can load. Upstream CMake downloads
#      Node + pnpm at configure time, which the Nix sandbox cannot do.
#   5. Builds OpenMeshCraft (the mesh boolean backend required by 2.9.x)
#      offline using upstream's deps/OpenMeshCraft wrapper and patches.
#
# The C++ package is built from a nixpkgs instantiation *without* this
# host's gcc.arch=znver5, so deps come from Hydra instead of a from-source
# world rebuild. Drop this overlay once nixpkgs ships 02.09.02.65 (or newer)
# with equivalent packaging; keep the crash-fix patches until they are
# upstream.
final: prev:
let
  version = "02.09.02.65";

  cacheablePkgs = import prev.path {
    system = prev.stdenv.hostPlatform.system;
    config.allowUnfree = true;
  };

  src = cacheablePkgs.fetchFromGitHub {
    owner = "bambulab";
    repo = "BambuStudio";
    tag = "v${version}";
    hash = "sha256-6Ai6R9dXF2UdLg8YCUdQumpo9k9Ctya4Uy4D/B5bEbc=";
  };

  # Lockfile was generated with pnpm 10.12.1 and uses `pnpm.overrides`, a
  # field pnpm 11 no longer reads (ERR_PNPM_LOCKFILE_CONFIG_MISMATCH).
  pnpm = cacheablePkgs.pnpm_10;

  devicePageSourceRoot = "${src.name}/src/slic3r/GUI/DeviceWeb/device_page";

  devicePageDist = cacheablePkgs.stdenv.mkDerivation {
    pname = "bambu-studio-device-page";
    inherit version src;
    sourceRoot = devicePageSourceRoot;

    pnpmDeps = cacheablePkgs.fetchPnpmDeps {
      pname = "bambu-studio-device-page";
      inherit version src pnpm;
      sourceRoot = devicePageSourceRoot;
      fetcherVersion = 3;
      hash = "sha256-FZEDKgMBXXUkxTa2py7O0cE8GzW8P/D02/FgkTKShp0=";
    };

    nativeBuildInputs = [
      cacheablePkgs.nodejs
      pnpm
      cacheablePkgs.pnpmConfigHook
      cacheablePkgs.writableTmpDirAsHomeHook
    ];

    buildPhase = ''
      runHook preBuild
      pnpm run build
      runHook postBuild
    '';

    installPhase = ''
      runHook preInstall
      mkdir -p $out
      cp -r dist/. $out/
      runHook postInstall
    '';
  };

  openMeshCraftSrc = cacheablePkgs.fetchFromGitHub {
    owner = "bambulab";
    repo = "OpenMeshCraft";
    rev = "0e8d12c3df54804393593ab5d86c05caa340cbee";
    hash = "sha256-oMh0FIJE5lXDxfIibspJCslEAUehuP8tDIqtqF3599Y=";
  };

  parallelHashmapSrc = cacheablePkgs.fetchFromGitHub {
    owner = "greg7mdp";
    repo = "parallel-hashmap";
    rev = "154c63489e84d5569d3b466342a2ae8fd99e4734";
    hash = "sha256-8PXyNxhYorPgnohs2u9xNOgpcBYpkRdnpSH+an8n59M=";
  };

  openMeshCraft = cacheablePkgs.stdenv.mkDerivation {
    pname = "bambu-studio-openmeshcraft";
    version = "0-unstable-${version}";
    src = openMeshCraftSrc;

    patches = [
      "${src}/deps/OpenMeshCraft/0001-OpenMeshCraft-coplanar-crash-fix.patch"
      "${src}/deps/OpenMeshCraft/0002-OpenMeshCraft-coincident-winding-labels-export.patch"
    ];

    postPatch = ''
      cp ${src}/deps/OpenMeshCraft/CMakeLists.txt.in CMakeLists.txt
      cp ${src}/deps/OpenMeshCraft/OpenMeshCraftConfig.cmake.in OpenMeshCraftConfig.cmake.in
      cp -r ${src}/deps/OpenMeshCraft/wrapper bambu_wrapper
      chmod -R u+w bambu_wrapper

      rmdir external/eigen external/parallel-hashmap
      ln -s ${cacheablePkgs.eigen}/include/eigen3 external/eigen
      cp -r ${parallelHashmapSrc} external/parallel-hashmap
      chmod -R u+w external/parallel-hashmap

      substituteInPlace cmake/OpenMeshCraft_ConfigureDeps.cmake \
        --replace-fail "set(Boost_USE_STATIC_LIBS ON)" "set(Boost_USE_STATIC_LIBS OFF)"

      cat > external/CMakeLists.txt <<'EOF'
find_path(OMC_STUDIO_GMP_INCLUDE_DIR NAMES gmp.h REQUIRED)
find_library(OMC_STUDIO_GMP_LIBRARY NAMES gmp libgmp REQUIRED)
add_library(GMP UNKNOWN IMPORTED GLOBAL)
set_target_properties(GMP PROPERTIES
  INTERFACE_INCLUDE_DIRECTORIES "''${OMC_STUDIO_GMP_INCLUDE_DIR}"
  IMPORTED_LOCATION "''${OMC_STUDIO_GMP_LIBRARY}")

find_path(OMC_STUDIO_MPFR_INCLUDE_DIR NAMES mpfr.h REQUIRED)
find_library(OMC_STUDIO_MPFR_LIBRARY NAMES mpfr libmpfr REQUIRED)
add_library(MPFR UNKNOWN IMPORTED GLOBAL)
set_target_properties(MPFR PROPERTIES
  INTERFACE_INCLUDE_DIRECTORIES "''${OMC_STUDIO_MPFR_INCLUDE_DIR}"
  IMPORTED_LOCATION "''${OMC_STUDIO_MPFR_LIBRARY}")

add_library(Eigen3 INTERFACE IMPORTED GLOBAL)
set_target_properties(Eigen3 PROPERTIES
  INTERFACE_INCLUDE_DIRECTORIES "''${CMAKE_CURRENT_SOURCE_DIR}/eigen")

add_subdirectory(''${CMAKE_CURRENT_SOURCE_DIR}/parallel-hashmap EXCLUDE_FROM_ALL)
add_subdirectory(''${CMAKE_CURRENT_SOURCE_DIR}/shewchuk-predicates EXCLUDE_FROM_ALL)

find_package(TBB REQUIRED CONFIG)
add_library(tbb INTERFACE IMPORTED GLOBAL)
set_target_properties(tbb PROPERTIES INTERFACE_LINK_LIBRARIES TBB::tbb)
EOF
    '';

    nativeBuildInputs = [
      cacheablePkgs.cmake
      cacheablePkgs.ninja
    ];

    buildInputs = [
      cacheablePkgs.boost183
      cacheablePkgs.eigen
      cacheablePkgs.gmp
      cacheablePkgs.mpfr
      cacheablePkgs.onetbb
    ];

    cmakeFlags = [
      (cacheablePkgs.lib.cmakeBool "OMC_BUILD_TEST" false)
      (cacheablePkgs.lib.cmakeBool "OMC_MASTER_PROJECT" false)
      (cacheablePkgs.lib.cmakeBool "OMC_BUILD_PREDICATES_GENERATOR" false)
      (cacheablePkgs.lib.cmakeBool "CMAKE_POSITION_INDEPENDENT_CODE" true)
      (cacheablePkgs.lib.cmakeBool "OMC_USE_STD_FORMAT" true)
      (cacheablePkgs.lib.cmakeBool "OMC_CMAKE_ENABLE_AVX" false)
      (cacheablePkgs.lib.cmakeBool "OMC_CMAKE_ENABLE_AVX2" false)
      (cacheablePkgs.lib.cmakeBool "OMC_CMAKE_ENABLE_FMA" false)
    ];
  };
in
{
  bambu-studio = cacheablePkgs.bambu-studio.overrideAttrs (old: {
    inherit version src;
    buildInputs = (old.buildInputs or [ ]) ++ [ openMeshCraft ];
    patches = [
      ./patches/bambu-studio/0000-nixpkgs-packaging-for-02.09.02.62.patch
      ./patches/bambu-studio/0001-fix-null-nozzle-group-deref.patch
      ./patches/bambu-studio/0002-drop-tbbmalloc-use-process-allocator.patch
      ./patches/bambu-studio/0003-wxmediactrl3-deep-copy-frame.patch
    ];

    # preConfigure, not preBuild: cmake runs in a separate build/ dir, so
    # relative copies in preBuild land in the wrong place.
    preConfigure =
      ''
        mkdir -p resources/web/device_page/dist
        cp -r ${devicePageDist}/. resources/web/device_page/dist/
      ''
      + (old.preConfigure or "");

    # Upstream 2.9.2 no longer installs top-level LICENSE.txt / README.md into $out.
    postInstall = ''
      for f in LICENSE.txt README.md; do
        if [ -e "$out/$f" ]; then
          mv "$out/$f" "$out/share/BambuStudio/$f"
        fi
      done
    '';

    passthru = (old.passthru or { }) // {
      inherit devicePageDist openMeshCraft;
    };
  });
}
