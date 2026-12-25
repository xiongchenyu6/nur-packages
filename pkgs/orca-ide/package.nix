{
  lib,
  pkgs,
  stdenv,
  dpkg,
  autoPatchelfHook,
  buildPackages,
  runtimeShell,
  alsa-lib,
  at-spi2-atk,
  cairo,
  cups,
  dbus,
  expat,
  glib,
  gsettings-desktop-schemas,
  gtk3,
  libdrm,
  libgbm,
  libglvnd,
  libnotify,
  libpulseaudio,
  libsecret,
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
  pipewire,
  speechd-minimal,
  systemd,
  vulkan-loader,
}:
let
  sources = import ../../_sources/generated.nix {
    inherit (pkgs)
      dockerTools
      fetchFromGitHub
      fetchgit
      fetchurl
      ;
  };

  platformSources = {
    "x86_64-linux" = sources.orca-ide-linux-x86_64;
  };

  platformSource =
    platformSources.${stdenv.hostPlatform.system}
      or (throw "Unsupported system: ${stdenv.hostPlatform.system}");

  appDir = "$out/lib/orca-ide";
  runtimeDependencies = [
    libglvnd
    vulkan-loader
    libnotify
    libpulseaudio
    libsecret
    pipewire
    speechd-minimal
  ];
in
stdenv.mkDerivation {
  pname = "orca-ide";
  inherit (platformSource) version src;

  nativeBuildInputs = [
    dpkg
    autoPatchelfHook
    # The binary wrapper cannot expand shell parameter expressions; use the
    # shell wrapper so the conditional Wayland/IME flags work.
    (buildPackages.wrapGAppsHook3.override { makeWrapper = buildPackages.makeShellWrapper; })
  ];
  buildInputs = [
    alsa-lib
    at-spi2-atk
    cairo
    cups
    dbus
    expat
    glib
    gsettings-desktop-schemas
    gtk3
    libdrm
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
    systemd
  ];
  inherit runtimeDependencies;

  unpackPhase = ''
    runHook preUnpack
    dpkg-deb -x "$src" .
    runHook postUnpack
  '';
  dontConfigure = true;
  dontBuild = true;
  dontStrip = true;

  installPhase = ''
    runHook preInstall

    mkdir -p "$out/lib" "$out/bin" "$out/share"
    cp -r opt/Orca "$out/lib/orca-ide"

    # Nix manages the package; let Orca fall back to a plain "update failed"
    # instead of trying to install a deb into the read-only store.
    rm "$out/lib/orca-ide/resources/app-update.yml"

    # Orca's binary doubles as its CLI; only inject Chromium/Wayland flags for
    # GUI launches (no args or a URL) so commands like `orca-ide status` work.
    cat > "$out/bin/orca-ide" <<EOF
    #!${runtimeShell}
    export LD_LIBRARY_PATH="$out/lib/orca-ide:/run/opengl-driver/lib:${
      lib.makeLibraryPath [
        libglvnd
        vulkan-loader
      ]
    }\''${LD_LIBRARY_PATH:+:\$LD_LIBRARY_PATH}"
    args=(--no-sandbox)
    if [ -n "\''${NIXOS_OZONE_WL:-}" ] && [ -n "\''${WAYLAND_DISPLAY:-}" ]; then
      ozone_flags=(--ozone-platform-hint=auto --enable-features=WaylandWindowDecorations --enable-wayland-ime=true --wayland-text-input-version=3)
      export ORCA_ELECTRON_ARGS="\''${ozone_flags[*]}\''${ORCA_ELECTRON_ARGS:+ \$ORCA_ELECTRON_ARGS}"
      case "\''${1-}" in
        "" | *://*) args+=("\''${ozone_flags[@]}") ;;
      esac
    fi
    exec "$out/lib/orca-ide/orca-ide" "\''${args[@]}" "\$@"
    EOF
    chmod +x "$out/bin/orca-ide"

    install -Dm644 usr/share/applications/orca-ide.desktop "$out/share/applications/orca-ide.desktop"
    substituteInPlace "$out/share/applications/orca-ide.desktop" \
      --replace-fail "Exec=/opt/Orca/orca-ide %U" "Exec=$out/bin/orca-ide %U"

    cp -r usr/share/icons "$out/share/"

    runHook postInstall
  '';

  # autoPatchelf must not touch the remote-host templates: orcad-template is
  # content-hash verified at runtime and ships foreign/musl ELF binaries that
  # would be relinked against this machine's glibc loader.
  preFixup = ''
    stash="$(mktemp -d)"
    mv "${appDir}/resources/orcad-template/targets" "$stash/targets"
    mv "${appDir}/resources/node_modules/@koromix/koffi-linux-x64/musl_x64" "$stash/musl_x64"
    restoreUnpatchedBundles() {
      mv "$stash/targets" "${appDir}/resources/orcad-template/targets"
      mv "$stash/musl_x64" "${appDir}/resources/node_modules/@koromix/koffi-linux-x64/musl_x64"
      rmdir "$stash"
    }
    postFixupHooks+=(restoreUnpatchedBundles)
  '';

  meta = with lib; {
    description = "AI agent IDE for parallel development (stablyai/orca)";
    homepage = "https://orca.dev/";
    changelog = "https://github.com/stablyai/orca/releases/tag/v${platformSource.version}";
    license = licenses.mit;
    sourceProvenance = with sourceTypes; [ binaryNativeCode ];
    maintainers = [ ];
    platforms = builtins.attrNames platformSources;
    mainProgram = "orca-ide";
  };
}
