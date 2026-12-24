{ pkgs }:

let
  python = pkgs.python3.withPackages (ps: [ ps.pygobject3 ]);
in
pkgs.runCommand "nslaunch-portals-tests" {
  nativeBuildInputs = [ python pkgs.dbus pkgs.xdg-dbus-proxy ];
} ''
  mkdir -p pkg/nslaunch tests
  cp ${../pkg/nslaunch/desktop_files.py} pkg/nslaunch/desktop_files.py
  cp ${../pkg/nslaunch/desktop_links.py} pkg/nslaunch/desktop_links.py
  cp ${../pkg/nslaunch/desktop_portal.py} pkg/nslaunch/desktop_portal.py
  cp ${../pkg/nslaunch/desktop_portal_paths.py} pkg/nslaunch/desktop_portal_paths.py
  cp ${../pkg/nslaunch/nslaunch_status.py} pkg/nslaunch/nslaunch_status.py
  cp ${./nslaunch-desktop-files-test.py} tests/nslaunch-desktop-files-test.py
  cp ${./nslaunch-portals-test.py} tests/nslaunch-portals-test.py
  python3 -B tests/nslaunch-desktop-files-test.py
  python3 -B tests/nslaunch-portals-test.py
  touch "$out"
''
