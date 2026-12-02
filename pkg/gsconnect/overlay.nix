final: prev:
let
  uuid = "gsconnect@andyholmes.github.io";
  extension = prev.gnomeExtensions.gsconnect;
  patched = assert extension.version == "74"; extension.overrideAttrs (old: {
    postPatch = (old.postPatch or "") + ''
      substituteInPlace src/shell/tooltip.js \
        --replace-fail 'y_align: St.Align.START,' 'y_align: Clutter.ActorAlign.START,'
    '';
    postFixup = (old.postFixup or "") + ''
      ln -s "${final.glib.makeSchemaPath "$out" "${old.pname}-${old.version}"}" \
        "$out/share/gnome-shell/extensions/${uuid}/schemas"
      ln -s "$out/share/locale" "$out/share/gnome-shell/extensions/${uuid}/locale"
    '';
  });
in
{
  gnome51Extensions = prev.gnome51Extensions // { ${uuid} = patched; };
  gnomeExtensions = prev.gnomeExtensions // { gsconnect = patched; };
}
