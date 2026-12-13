{ lib, runCommand, gnome-shell, nsmaint, nslaunch, nslaunchManager ? null }:

let
  uuid = "nslaunch@7mind.io";
  managerBin = if nslaunchManager != null then lib.getExe nslaunchManager else "nslaunch-manager";
in
runCommand "gnome-shell-extension-nslaunch" {
  passthru.extensionUuid = uuid;
  metadata = builtins.toJSON {
    inherit uuid;
    name = "Sandboxes";
    description = "Monitor nslaunch applications, quick-launch sandboxes, and open the Sandbox Manager";
    shell-version = [ (lib.versions.major gnome-shell.version) ];
  };
} ''
  destination="$out/share/gnome-shell/extensions/${uuid}"
  install -d "$destination"
  printf '%s\n' "$metadata" > "$destination/metadata.json"
  substitute ${./extension.js} "$destination/extension.js" \
    --replace-fail '@nsmaint@' ${lib.getExe nsmaint} \
    --replace-fail '@nslaunch@' ${lib.getExe nslaunch} \
    --replace-fail '@nslaunchManager@' ${lib.escapeShellArg managerBin}
  install -m 0644 ${./trayRestore.js} "$destination/trayRestore.js"
''
