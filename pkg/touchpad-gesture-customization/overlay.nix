touchpadInput: _final: prev:
{
  gnome-shell-extension-touchpad-gesture-customization-app-expose =
    touchpadInput.packages.${prev.stdenv.hostPlatform.system}.default;
}
