{ lib, runCommand, python3, llvmPackages_21, systemd }:

runCommand "gnome-shell-unfreeze" {
  src = ./gnome-shell-unfreeze;
  meta = {
    description = "Inspect the GNOME Shell 51.1 GJS/GSettings deadlock and attempt last-resort recovery";
    mainProgram = "gnome-shell-unfreeze";
    platforms = [ "x86_64-linux" ];
  };
} ''
  tool="$out/bin/gnome-shell-unfreeze"
  install -Dm755 "$src" "$tool"
  substituteInPlace "$tool" \
    --replace-fail '#!/usr/bin/env -S python3 -IBS' '#!${python3.interpreter} -IBS' \
    --replace-fail '/run/current-system/sw/bin/busctl' '${lib.getExe' systemd "busctl"}' \
    --replace-fail "$(grep '^LLDB = ' "$src")" "LLDB = Path('${lib.getExe' llvmPackages_21.lldb "lldb"}')"
  "$tool" --help >/dev/null
''
