touchpadInput: _final: prev:
{
  gnome-shell-extension-touchpad-gesture-customization-app-expose =
    touchpadInput.packages.${prev.stdenv.hostPlatform.system}.default.overrideAttrs (old: {
      # GNOME 51 removed the global Clutter backend accessor.
      postPatch = (old.postPatch or "") + ''
        substituteInPlace extension/src/utils/keyboard.ts \
          --replace-fail 'const seat = Clutter.get_default_backend().get_default_seat();' \
          'const backend = typeof Clutter.get_default_backend === "function"
            ? Clutter.get_default_backend()
            : global.stage.get_context().get_backend();
        const seat = backend.get_default_seat();'
      '';
    });
}
