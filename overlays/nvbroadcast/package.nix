# NV Broadcast (unofficial NVIDIA Broadcast for Linux) — AI virtual camera and
# microphone effects (background blur/replace, auto frame, noise removal).
# Upstream: https://github.com/Hkshoonya/nvidia-broadcast-linux (GPL-3.0-or-later)
#
# Upstream is a Python GTK4/Libadwaita app whose runtime pulls mediapipe,
# onnxruntime and OpenCV from PyPI. Building mediapipe from source needs a
# Bazel toolchain and many hours, so the exact wheel set for CPython 3.13 on
# x86_64-linux is pinned by hash in wheels.json and pip installs it offline
# from the Nix store. The GTK4, Libadwaita and GStreamer bindings come from
# nixpkgs, not from wheels.
#
# Optional CUDA/TensorRT/whisper runtimes are not in the closure. The app's own
# "install runtime" button calls pip against
# `${XDG_DATA_HOME:-~/.local/share}/nvbroadcast/runtime`, a user-writable
# directory that the wrapper puts on PYTHONPATH. Upstream blocks that path when
# it thinks the environment is installer-managed, so
# patches/allow-runtime-install.diff lifts the block and retargets pip there.
{
  lib,
  stdenv,
  stdenvNoCC,
  fetchurl,
  fetchFromGitHub,
  makeWrapper,
  gobject-introspection,
  python313,
  python313Packages,
  gtk4,
  libadwaita,
  glib,
  gdk-pixbuf,
  graphene,
  pango,
  cairo,
  harfbuzz,
  gst_all_1,
  libglvnd,
  libxcb,
  libxkbcommon,
  zlib,
  pipewire,
  pulseaudio,
  psmisc,
  v4l-utils,
  xdg-utils,
  libayatana-appindicator,
  gsettings-desktop-schemas,
  shared-mime-info,
  adwaita-icon-theme,
  bashInteractive,
  coreutils,
  util-linux,
  which,
  dbus,
}:

let
  sources = lib.importJSON ./sources.json;
  wheels = lib.importJSON ./wheels.json;

  python = python313;
  sitePackagesRel = "lib/python${python.pythonVersion}/site-packages";

  # Every wheel in the set, in one store path, for an offline pip run.
  wheelhouse = stdenvNoCC.mkDerivation {
    name = "nvbroadcast-${sources.version}-wheelhouse";
    dontUnpack = true;
    buildCommand = ''
      mkdir -p "$out"
      ${lib.concatMapStringsSep "\n" (
        w:
        "install -m644 ${
          fetchurl {
            url = w.url;
            hash = w.hash;
          }
        } \"$out\"/${w.name}"
      ) wheels.packages}
    '';
  };

  # Desktop bindings come from nixpkgs so they match the system GTK/GStreamer.
  bindingsPath = python313Packages.makePythonPath [
    python313Packages.pygobject3
    python313Packages.pycairo
    python313Packages.gst-python
  ];

  # Typelibs live in the `lib` output; the default output of gstreamer is `bin`.
  typelibPath = lib.makeSearchPath "lib/girepository-1.0" (
    map lib.getLib [
      glib
      gtk4
      libadwaita
      gdk-pixbuf
      graphene
      cairo
      pango
      harfbuzz
      gobject-introspection
      gst_all_1.gstreamer
      gst_all_1.gst-plugins-base
      libayatana-appindicator
    ]
  );

  gstPlugins = lib.makeSearchPath "lib/gstreamer-1.0" [
    gst_all_1.gst-plugins-base
    gst_all_1.gst-plugins-good
    gst_all_1.gst-plugins-bad
    gst_all_1.gst-plugins-ugly
    gst_all_1.gst-libav
  ];

  libraryPath = lib.makeLibraryPath [
    stdenv.cc.cc.lib
    zlib
    glib
    gtk4
    libadwaita
    gdk-pixbuf
    graphene
    pango
    cairo
    harfbuzz
    libglvnd
    libxcb
    libxkbcommon
    gst_all_1.gstreamer
    gst_all_1.gst-plugins-base
    libayatana-appindicator
  ];

  # Tools the app shells out to: pw-loopback (virtual microphone), pactl
  # (speaker routing), fuser (camera power save), v4l2-ctl (device checks),
  # xdg-open (release page), gdbus.
  runtimeTools = lib.makeBinPath [
    bashInteractive
    coreutils
    util-linux
    which
    pipewire
    pulseaudio
    psmisc
    v4l-utils
    xdg-utils
    dbus
  ];
in
stdenv.mkDerivation (finalAttrs: {
  pname = "nvbroadcast";
  inherit (sources) version;

  src = fetchFromGitHub {
    owner = "Hkshoonya";
    repo = "nvidia-broadcast-linux";
    rev = sources.tag;
    hash = sources.hash;
  };

  nativeBuildInputs = [
    gobject-introspection
    makeWrapper
    python
    python313Packages.setuptools
    python313Packages.wheel
  ];

  buildInputs = [
    glib
    gtk4
    libadwaita
    gdk-pixbuf
    graphene
    pango
    cairo
    harfbuzz
    libglvnd
    libxcb
    libxkbcommon
    gst_all_1.gstreamer
    gst_all_1.gst-plugins-base
  ];

  dontConfigure = true;
  dontBuild = true;
  dontStrip = true;
  dontPatchELF = true;

  postPatch = ''
    ${python.interpreter} ${./patches/allow-runtime-install.py}
    substituteInPlace src/nvbroadcast/core/dependency_installer.py \
      --replace-fail '@pip@' '${lib.getExe python313Packages.pip}'
  '';

  # The `cpu` extra supplies ONNX Runtime, which upstream keeps out of the
  # base dependencies so the CUDA variant can own it instead. The GPU variant
  # is installed on demand into NVBROADCAST_RUNTIME_SITE.
  installPhase = ''
    runHook preInstall
    export HOME="$TMPDIR"
    export PYTHONPATH=${python313Packages.setuptools}/${sitePackagesRel}:${python313Packages.wheel}/${sitePackagesRel}

    ${lib.getExe python313Packages.pip} install \
      --no-index --find-links ${wheelhouse} --no-build-isolation \
      --ignore-installed \
      --no-warn-script-location --prefix "$out" '.[cpu]'

    # Drop the console scripts of the wheel dependencies; only the app's own
    # commands belong in the user's PATH.
    find "$out/bin" -maxdepth 1 -type f \
      ! -name nvbroadcast ! -name nvbroadcast-vcam -delete

    runHook postInstall
  '';

  postFixup = ''
    site="$out/${sitePackagesRel}"
    resources="$site/nvbroadcast/core/resources.py"
    if [ -f "$resources" ]; then
      substituteInPlace "$resources" \
        --replace-fail 'Path(sys.prefix) / "share"' 'Path("${placeholder "out"}/share")'
    fi

    for prog in nvbroadcast nvbroadcast-vcam; do
      mv "$out/bin/$prog" "$out/bin/.$prog-wrapped"
      makeWrapper "$out/bin/.$prog-wrapped" "$out/bin/$prog" \
        --suffix PYTHONPATH : "$site:${bindingsPath}" \
        --set GI_TYPELIB_PATH "${typelibPath}" \
        --suffix XDG_DATA_DIRS : "$out/share" \
        --suffix XDG_DATA_DIRS : "${
          lib.makeSearchPath "share" [
            gsettings-desktop-schemas
            shared-mime-info
            adwaita-icon-theme
          ]
        }" \
        --set GSETTINGS_SCHEMA_DIR "${gsettings-desktop-schemas}/share/glib-2.0/schemas" \
        --set GST_PLUGIN_SYSTEM_PATH_1_0 "${gstPlugins}" \
        --set GST_PLUGIN_SCANNER_1_0 "${gst_all_1.gst-plugins-base}/libexec/gstreamer-1.0/gst-plugin-scanner" \
        --prefix LD_LIBRARY_PATH : "${libraryPath}:/run/opengl-driver/lib" \
        --prefix PATH : "${runtimeTools}" \
        --set PYTHONNOUSERSITE "1" \
        --set-default NVBROADCAST_RUNTIME_SITE "''${XDG_DATA_HOME:-''${HOME}/.local/share}/nvbroadcast/runtime" \
        --run 'if [ -d "''${NVBROADCAST_RUNTIME_SITE}" ]; then export PYTHONPATH="''${NVBROADCAST_RUNTIME_SITE}:''${PYTHONPATH}"; fi'
    done
  '';

  doInstallCheck = true;
  installCheckPhase = ''
    runHook preInstallCheck
    export HOME="$TMPDIR"
    export XDG_DATA_HOME="$TMPDIR/share"
    export PATH="$out/bin:$PATH"
    export PYTHONPATH="$out/${sitePackagesRel}:${bindingsPath}"
    export LD_LIBRARY_PATH="${libraryPath}"
    export GI_TYPELIB_PATH="${typelibPath}"
    export GST_PLUGIN_SYSTEM_PATH_1_0="${gstPlugins}"
    ${python.interpreter} - <<'PY'
    import nvbroadcast, mediapipe, onnxruntime, av, pyrnnoise, cv2
    from nvbroadcast.core import resources

    assert resources.find_app_icon().is_file()
    assert resources.find_backgrounds_dir().is_dir()

    # The GUI itself needs a display; check that every typelib it imports resolves.
    import gi

    gi.require_version("Gst", "1.0")
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gst, Gtk

    assert Adw and Gst and Gtk
    PY
    runHook postInstallCheck
  '';

  meta = {
    description = "AI virtual camera and microphone effects for Linux (unofficial NVIDIA Broadcast)";
    longDescription = ''
      AI-powered virtual camera with background removal, blur, replacement,
      video enhancement, auto framing and noise cancellation, plus a virtual
      microphone and local meeting transcription.
    '';
    homepage = "https://github.com/Hkshoonya/nvidia-broadcast-linux";
    changelog = "https://github.com/Hkshoonya/nvidia-broadcast-linux/releases/tag/${sources.tag}";
    license = lib.licenses.gpl3Plus;
    mainProgram = "nvbroadcast";
    platforms = [ "x86_64-linux" ];
  };
})
