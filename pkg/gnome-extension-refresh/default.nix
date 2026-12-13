{ runCommand, writeText }:

let
  uuid = "refresh-extensions@smind";
  metadata = writeText "extension-metadata.json" (builtins.toJSON {
    inherit uuid;
    name = "Refresh Extensions";
    description = "Discover new GNOME Shell extensions and restart active extensions without logging out.";
    shell-version = [ "51" ];
  });
in
runCommand "gnome-shell-extension-refresh-extensions" {
  passthru.extensionUuid = uuid;
} ''
  extension="$out/share/gnome-shell/extensions/${uuid}"
  install -Dm644 ${metadata} "$extension/metadata.json"
  install -Dm644 ${./extension.js} "$extension/extension.js"
''
