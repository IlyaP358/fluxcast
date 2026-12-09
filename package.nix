{
  lib,
  testers,
  python3,
  fetchFromGitHub,
  makeWrapper,
  wrapGAppsHook3,
  gobject-introspection,
  ffmpeg,
  wf-recorder,
  networkmanager,
  wpa_supplicant,
  iw,
  dnsmasq,
  pulseaudio,
  glib,
  libnotify,
  xrandr,
  iproute2,
  gst_all_1,
}:
python3.pkgs.buildPythonApplication (finalAttrs: {
  pname = "fluxcast";
  version = "0.3.1";

  src = fetchFromGitHub {
    owner = "IlyaP358";
    repo = "fluxcast";
    tag = "v${finalAttrs.version}";
    hash = "sha256-+xvlaDh8kUjWXoz3gLkCkjDBhxjNjaGRqMRyvJlRb0U=";
  };

  pyproject = true;
  build-system = with python3.pkgs; [hatchling];

  dependencies = with python3.pkgs; [
    upnpclient
    pychromecast
    dbus-next
    pillow
    pystray
    pygobject3
    gst-python
    # The tray's settings/about windows are tkinter UIs; without this the
    # app starts but every GUI window reports missing tk libraries.
    tkinter
  ];

  # Build-time guard: fail if tkinter is not importable in the closure.
  pythonImportsCheck = [ "tkinter" ];

  nativeBuildInputs = [
    makeWrapper
    wrapGAppsHook3
    gobject-introspection
  ];

  postPatch = ''
    substituteInPlace src/version.py \
      --replace-fail '__installed_version__ = "dev"' '__installed_version__ = "${finalAttrs.version}"'
  '';

  makeWrapperArgs = [
    "--prefix"
    "PATH"
    ":"
    (lib.makeBinPath [
      ffmpeg
      wf-recorder
      networkmanager
      wpa_supplicant
      iw
      dnsmasq
      pulseaudio
      glib
      libnotify
      xrandr
      iproute2
    ])
    "--prefix"
    "GST_PLUGIN_SYSTEM_PATH"
    ":"
    (lib.makeSearchPathOutput "lib" "lib/gstreamer-1.0" (
      with gst_all_1; [
        gstreamer
        gst-plugins-base
        gst-plugins-good
        gst-plugins-bad
        gst-plugins-ugly
        gst-libav
      ]
    ))
  ];

  postInstall = ''
    install -Dm644 meta/fluxcast.desktop $out/share/applications/fluxcast.desktop
    substituteInPlace $out/share/applications/fluxcast.desktop \
      --replace-fail "Exec=fluxcast" "Exec=$out/bin/fluxcast"
    install -Dm644 src/assets/flcast_logo_512x512.png $out/share/icons/hicolor/512x512/apps/fluxcast.png
    install -Dm644 meta/zz-dev.fluxcast.wpa-supplicant.conf $out/share/dbus-1/system.d/zz-dev.fluxcast.wpa-supplicant.conf
  '';

  passthru.tests = {
    version = testers.testVersion {
      package = finalAttrs.finalPackage;
      command = "fluxcast --version";
    };
  };

  meta = with lib; {
    description = "Stream Linux desktop to TV via Miracast/WFD, DLNA, or Cast";
    longDescription = ''
      FluxCast streams your Linux desktop to a Smart TV via Miracast/WFD,
      DLNA, or Chromecast. Capture is done with wf-recorder (Wayland) or
      ffmpeg (X11); P2P setup uses NetworkManager and wpa_supplicant.
    '';
    homepage = "https://github.com/IlyaP358/fluxcast";
    changelog = "https://github.com/IlyaP358/fluxcast/releases/tag/v${version}";
    license = licenses.gpl3Plus;
    platforms = ["x86_64-linux"];
    mainProgram = "fluxcast";
  };
})
