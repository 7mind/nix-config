{ lib, stdenvNoCC, src, glib, libxml2 }:

let
  metadata = builtins.fromJSON (builtins.readFile "${src}/metadata.json");
  uuid = metadata.uuid;
in
stdenvNoCC.mkDerivation {
  pname = "gnome-shell-extension-dash-it";
  version = metadata."version-name";

  inherit src;

  nativeBuildInputs = [ glib libxml2 ];

  buildPhase = ''
    runHook preBuild
    glib-compile-resources --sourcedir=data/icons --target=resources.gresource data/resources.gresource.xml
    glib-compile-schemas --strict schemas
    runHook postBuild
  '';

  installPhase = ''
    runHook preInstall
    extension="$out/share/gnome-shell/extensions/${uuid}"
    mkdir -p "$extension"
    cp -r *.js *.css metadata.json resources.gresource locale schemas settings "$extension/"
    runHook postInstall
  '';

  passthru = {
    extensionUuid = uuid;
    shellVersions = metadata."shell-version";
  };

  meta = {
    description = "Move minimized GNOME Overview windows to the Dash";
    homepage = "https://github.com/neko-kai/dash-it";
    license = lib.licenses.gpl3Only;
    platforms = lib.platforms.linux;
  };
}
