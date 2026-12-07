{
  lib,
  pkgs,
  stdenv,
  dpkg,
  undmg,
  autoPatchelfHook,
  makeWrapper,
  wrapGAppsHook3,
  # Tauri shell
  gtk3,
  glib,
  gdk-pixbuf,
  openssl,
  wayland,
  libayatana-appindicator,
  zenity,
  # Bundled Electron runtime (runtime/<platform>/)
  alsa-lib,
  at-spi2-atk,
  at-spi2-core,
  cairo,
  cups,
  dbus,
  expat,
  libgbm,
  libGL,
  libx11,
  libxcb,
  libxcomposite,
  libxdamage,
  libxext,
  libxfixes,
  libxkbcommon,
  libxrandr,
  nspr,
  nss,
  pango,
  systemdLibs,
}:
let
  sources = import ../../_sources/generated.nix {
    inherit (pkgs)
      fetchurl
      dockerTools
      fetchgit
      fetchFromGitHub
      ;
  };

  platformSources = {
    "x86_64-linux" = sources.deepseek-harness-desktop-linux-x86_64;
    "aarch64-linux" = sources.deepseek-harness-desktop-linux-arm64;
    "aarch64-darwin" = sources.deepseek-harness-desktop-darwin-arm64;
    "x86_64-darwin" = sources.deepseek-harness-desktop-darwin-x86_64;
  };

  platformSource =
    platformSources.${stdenv.hostPlatform.system}
      or (throw "Unsupported system: ${stdenv.hostPlatform.system}");

  isLinux = stdenv.hostPlatform.isLinux;

  # Upstream's productName; it names the resource dir under lib/ on Linux and
  # the .app bundle on macOS.
  appName = "DSH Tauri";

  # The .deb ships tailwind's native addon for both Linux arches; the one for
  # the other arch can never load and would make autoPatchelfHook fail.
  foreignOxide =
    if stdenv.hostPlatform.isAarch64 then "oxide-linux-x64-gnu" else "oxide-linux-arm64-gnu";
in
stdenv.mkDerivation {
  pname = "deepseek-harness-desktop";
  inherit (platformSource) version src;

  nativeBuildInputs =
    lib.optionals isLinux [
      dpkg
      autoPatchelfHook
      wrapGAppsHook3
    ]
    ++ lib.optionals (!isLinux) [
      undmg
      makeWrapper
    ];

  # From the NEEDED entries of the shell binary and the bundled Electron
  # runtime. Notably no webkitgtk: since 0.2x the window is rendered by the
  # bundled Electron (electron-rs), not by WebKitGTK.
  buildInputs = lib.optionals isLinux [
    gtk3
    glib
    gdk-pixbuf
    openssl
    wayland
    alsa-lib
    at-spi2-atk
    at-spi2-core
    cairo
    cups
    dbus
    expat
    libgbm
    libx11
    libxcb
    libxcomposite
    libxdamage
    libxext
    libxfixes
    libxkbcommon
    libxrandr
    nspr
    nss
    pango
    systemdLibs
    stdenv.cc.cc.lib
  ];

  # dlopen()ed, so absent from DT_NEEDED:
  #   - the tray icon library (libappindicator-sys)
  #   - libGL/libEGL for Electron's GPU process
  runtimeDependencies = lib.optionals isLinux [
    libayatana-appindicator
    libGL
    systemdLibs
  ];

  unpackPhase =
    if isLinux then
      ''
        runHook preUnpack
        dpkg-deb -x $src .
        runHook postUnpack
      ''
    else
      ''
        runHook preUnpack
        undmg $src
        runHook postUnpack
      '';

  installPhase =
    if isLinux then
      ''
        runHook preInstall

        mkdir -p $out
        cp -r usr/bin usr/lib usr/share $out/
        rm -rf "$out/lib/${appName}/resources/node_modules/@tailwindcss/${foreignOxide}"

        # chrome-sandbox only works setuid root, which the store cannot do;
        # without it Chromium falls back to the user-namespace sandbox.
        find "$out/lib/${appName}/runtime" -name chrome-sandbox -delete

        # Space-free desktop id, and pass dsh:// deep links through.
        mv "$out/share/applications/${appName}.desktop" \
          $out/share/applications/deepseek-harness-desktop.desktop
        substituteInPlace $out/share/applications/deepseek-harness-desktop.desktop \
          --replace-fail 'Exec=deepseek-harness-desktop' "Exec=$out/bin/deepseek-harness-desktop %u"

        runHook postInstall
      ''
    else
      ''
        runHook preInstall

        mkdir -p $out/Applications $out/bin
        cp -r "${appName}.app" $out/Applications/
        makeWrapper "$out/Applications/${appName}.app/Contents/MacOS/deepseek-harness-desktop" \
          $out/bin/deepseek-harness-desktop

        runHook postInstall
      '';

  # zenity backs the app's native file/message dialogs on Linux (a .deb
  # Depends).
  preFixup = lib.optionalString isLinux ''
    gappsWrapperArgs+=(
      --prefix PATH : "${lib.makeBinPath [ zenity ]}"
    )
  '';

  # The .app is signed by upstream; stripping or patching it would void the
  # signature and Gatekeeper would refuse to launch it.
  dontFixup = !isLinux;

  meta = with lib; {
    description = "Desktop client for DeepSeek Harness (DSH Tauri)";
    homepage = "https://github.com/dsh-tauri/deepseek-harness-desktop";
    changelog = "https://github.com/dsh-tauri/deepseek-harness-desktop/releases/tag/v${platformSource.version}";
    license = licenses.mit;
    sourceProvenance = with sourceTypes; [ binaryNativeCode ];
    maintainers = [ ];
    platforms = builtins.attrNames platformSources;
    mainProgram = "deepseek-harness-desktop";
  };
}
