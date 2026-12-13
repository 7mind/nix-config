{ lib, pkgs, makeDesktopItem, nsmaint, nslaunch }:

let
  python = pkgs.python3.withPackages (ps: [ ps.pygobject3 ]);
  desktop = makeDesktopItem {
    name = "nslaunch-manager";
    desktopName = "Sandboxes";
    genericName = "VPN Sandbox Manager";
    comment = "Monitor and configure isolated nslaunch VPN sandboxes";
    exec = "nslaunch-manager %U";
    icon = "security-high-symbolic";
    categories = [ "System" "Network" "Settings" ];
    startupWMClass = "io.smind.nslaunch.Manager";
    terminal = false;
  };
in
pkgs.stdenvNoCC.mkDerivation {
  pname = "nslaunch-manager";
  version = "1.0.0";
  dontUnpack = true;
  nativeBuildInputs = [ pkgs.wrapGAppsHook4 pkgs.gobject-introspection ];
  buildInputs = [ pkgs.gtk4 pkgs.libadwaita pkgs.librsvg ];

  installPhase = ''
    runHook preInstall
    install -Dm644 ${../manager.py} "$out/share/nslaunch-manager/manager.py"
    install -d "$out/bin"
    cat > "$out/bin/nslaunch-manager" <<EOF
    #!${pkgs.runtimeShell}
    export NSLAUNCH_MAINT_BIN=${lib.getExe nsmaint}
    export NSLAUNCH_BIN=${lib.getExe nslaunch}
    exec ${python}/bin/python3 "$out/share/nslaunch-manager/manager.py" "\$@"
    EOF
    chmod +x "$out/bin/nslaunch-manager"
    install -Dm644 "${desktop}/share/applications/nslaunch-manager.desktop" \
      "$out/share/applications/nslaunch-manager.desktop"
    runHook postInstall
  '';

  meta.mainProgram = "nslaunch-manager";
}
