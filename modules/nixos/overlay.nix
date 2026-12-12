{
  pkgs,
  cfg-meta,
  cfg-flakes,
  inputs,
  ...
}:

{
  nixpkgs.overlays = [
    (import ../../pkg/dim-completed-calendar-events/overlay.nix)
    (import ../../pkg/gsconnect/overlay.nix)
    (import ../../pkg/touchpad-gesture-customization/overlay.nix inputs.touchpad-gesture-customization-app-expose)
    (final: prev: {
      hyprwhspr = prev.callPackage ../../pkg/hyprwhspr { src = inputs.hyprwhspr; };

      # Standalone ghostty terminfo, avoiding the full GUI app (gtk4, libadwaita,
      # gstreamer, ...): compiled with tic from the vendored terminfo source,
      # because upstream's dedicated terminfo output is a split output of the
      # full ghostty derivation and building it builds all of ghostty.
      ghostty-terminfo = prev.callPackage ../../pkg/ghostty-terminfo { };

      # writeShellApplication's script gate shellchecks with shellcheck-minimal
      # (the no-docs haskell ShellCheck, kept pandoc-free on purpose). Neither
      # that variant nor the docs-enabled shellcheck is substitutable on the
      # raspi hosts: their nixos-raspberrypi overlay rebuilds jemalloc with
      # --with-lg-page=14 (16K pages), which invalidates the whole haskell
      # build closure (GHC, pandoc, ~360 packages) just to shellcheck switch
      # scripts. Evaluate shellcheck from an unoverlaid nixpkgs instance: same
      # version, same checks, and Hydra's build is substitutable.
      shellcheck-minimal =
        (import prev.path {
          system = prev.stdenv.hostPlatform.system;
        }).shellcheck;

      # intel-llvm's Sphinx docs targets run with warnings-as-errors and
      # Sphinx >= 8.2 trips over the SYCL attribute examples (pygments
      # misc.highlighting_failure warnings become fatal) — upstream:
      # intel/llvm#23649. The toolchain is consumed for its compiler and
      # libraries, so drop docs/manpages via the package's own switch
      # (upstream-verified alternative that keeps docs:
      # -DSPHINX_WARNINGS_AS_ERRORS=OFF).
      intel-llvm = prev.intel-llvm.overrideScope (llvm-final: llvm-prev: {
        unwrapped = llvm-prev.unwrapped.override { enableManpages = false; };
      });

      # Pi's 16 KiB jemalloc forces an Arrow rebuild, where the Azure tests
      # failed on ARM builders. Leave amd64 on the stock cacheable derivation.
      arrow-cpp =
        if prev.stdenv.hostPlatform.isAarch64 then
          prev.arrow-cpp.override { enableAzure = false; }
        else
          prev.arrow-cpp;

      # KDE's released Plasma Camera still references the pre-0.8 libcamera enums.
      kdePackages = prev.kdePackages.overrideScope (_: kdePrev: {
        plasma-camera =
          if kdePrev.plasma-camera.version == "26.08.3" && prev.lib.versionAtLeast final.libcamera.version "0.8.0" then
            kdePrev.plasma-camera.overrideAttrs (old: {
              patches = (old.patches or [ ]) ++ [
                (final.fetchurl {
                  url = "https://github.com/KDE/plasma-camera/commit/7faa4d51fb38b6734111297adaf25232f471bdd8.patch";
                  hash = "sha256-NjPyZKdj7RxYJ6rmFejOfv1ovRDKOEgt1GU7sT9yXVY=";
                })
              ];
            })
          else
            kdePrev.plasma-camera;
      });

      # vmnet-natd is the package's only ET_EXEC (non-PIE) daemon binary.
      # patchelf's rpath relocation (autoPatchelfHook) moves its .dynamic
      # into a read-only LOAD segment, so glibc's loader segfaults in
      # dl_main before main() and vmware-networks can never start NAT on
      # vmnet8 (upstream: NixOS/patchelf#146, NixOS/patchelf#152). Run
      # autoPatchelf manually on everything except vmnet-natd, then patch
      # natd's interpreter only and supply its libraries via a wrapper.
      vmware-workstation = prev.vmware-workstation.overrideAttrs (old: {
        dontAutoPatchelf = true;
        postFixup = ''
          mapfile -t vmwareBinFiles < <(find "$out/bin" -type f ! -name vmnet-natd -print)
          autoPatchelf -- "$out/lib" "''${vmwareBinFiles[@]}"

          patchelf --set-interpreter "$(cat "$NIX_CC/nix-support/dynamic-linker")" "$out/bin/vmnet-natd"
          wrapProgram "$out/bin/vmnet-natd" \
            --prefix LD_LIBRARY_PATH : "${prev.lib.makeLibraryPath [ prev.openssl prev.stdenv.cc.libc ]}"
        '';
      });
    })
    (
      _self: super: {
        ip-update = pkgs.callPackage "${cfg-meta.paths.pkg}/ip-update/ip-update.nix" { };

        nordvpn-wireguard-extractor =
          pkgs.callPackage "${cfg-meta.paths.pkg}/nordvpn-wireguard-extractor/default.nix"
            { };

        gnome-shortcut-inhibitor =
          pkgs.callPackage "${cfg-meta.paths.pkg}/gnome-shortcut-inhibitor/default.nix"
            { };

        gnome-shell-extension-classic-app-switcher =
          pkgs.callPackage "${cfg-meta.paths.pkg}/classic-app-switcher/default.nix"
            {
              src = inputs.classic-app-switcher;
            };

        menlo = pkgs.callPackage "${cfg-meta.paths.pkg}/menlo/menlo.nix" { };

        extract-initrd = pkgs.callPackage "${cfg-meta.paths.pkg}/extract-initrd/default.nix" { };

        netns-run = pkgs.callPackage "${cfg-meta.paths.pkg}/netns-run/default.nix" { };

        music-meta-fix = pkgs.callPackage "${cfg-meta.paths.pkg}/music-meta-fix/default.nix" { };

        saic-mqtt-gateway = pkgs.callPackage "${cfg-meta.paths.pkg}/saic-mqtt-gateway/default.nix" { };

        hoymiles-mqtt-bridge =
          pkgs.callPackage "${cfg-meta.paths.pkg}/hoymiles-mqtt-bridge/default.nix"
            { };

        enocean-mqtt = pkgs.callPackage "${cfg-meta.paths.pkg}/enocean-mqtt/default.nix" { };

        matter-mqtt-bridge = pkgs.callPackage "${cfg-meta.paths.pkg}/matter-mqtt-bridge/default.nix" { };

        resock = pkgs.callPackage "${cfg-meta.paths.pkg}/resock/default.nix" { };
        flexisip = pkgs.callPackage "${cfg-meta.paths.pkg}/flexisip/default.nix" { };
        flexisip-conference = pkgs.callPackage "${cfg-meta.paths.pkg}/flexisip-conference/default.nix" { };
        flexisip-http-file-transfer-server =
          pkgs.callPackage "${cfg-meta.paths.pkg}/flexisip-http-file-transfer-server/default.nix"
            { };

        zigbee-mqtt-import = pkgs.callPackage "${cfg-meta.paths.pkg}/zigbee-mqtt-import/default.nix" { };
        linux-3-finger-drag = pkgs.callPackage "${cfg-meta.paths.pkg}/linux-3-finger-drag/default.nix" { };

        # Workaround for NAS-WR01ZE bit-31 firmware bug (zwave-js/zwave-js#2692):
        # device randomly sets bit 31 in the 4-byte meter report mantissa, giving
        # values near -21,474,836 instead of small positives; mask the MSB when the
        # parsed value is implausibly negative. Applied on top of nixpkgs'
        # zwave-js-ui (11.22.2 / zwave-js 15.27.0); the compiled MeterCC strings
        # were re-checked against that release.
        zwave-js-ui =
          let
            bit31Fix = "if (value < -1e6) { const _p = data.subarray(offset + 1); const _prec = (_p[0] & 224) >>> 5; const _sz = _p[0] & 7; if (_sz === 4) value = (((_p[1] & 0x7F) << 24) | (_p[2] << 16) | (_p[3] << 8) | _p[4]) / Math.pow(10, _prec); }";
            meterCCPath = "lib/node_modules/zwave-js-ui/node_modules/@zwave-js/cc/build";
          in
          super.zwave-js-ui.overrideAttrs (old: {
            postInstall = (old.postInstall or "") + ''
              substituteInPlace "$out/${meterCCPath}/cjs/cc/MeterCC.js" \
                --replace-fail \
                "const { scale: scale1Bits10, value, bytesRead } = (0, import_core.parseFloatWithScale)(data.subarray(offset + 1));" \
                "let { scale: scale1Bits10, value, bytesRead } = (0, import_core.parseFloatWithScale)(data.subarray(offset + 1)); ${bit31Fix}"
              substituteInPlace "$out/${meterCCPath}/esm/cc/MeterCC.js" \
                --replace-fail \
                "const { scale: scale1Bits10, value, bytesRead, } = parseFloatWithScale(data.subarray(offset + 1));" \
                "let { scale: scale1Bits10, value, bytesRead, } = parseFloatWithScale(data.subarray(offset + 1)); ${bit31Fix}"
            '';
          });

        # Use the complete upstream 24.0.0 release (tag commit 86036c129fcef897d2fa8ce6034307a8772a4921).
        # The paired pjproject archive matches third-party/versions.mak.
        asterisk = super.asterisk.overrideAttrs (old: rec {
          version = "24.0.0";
          src = super.fetchurl {
            url = "https://downloads.asterisk.org/pub/telephony/asterisk/old-releases/asterisk-${version}.tar.gz";
            hash = "sha256-7OQqdbyWUYAAfFawPy/R3ISE64T8TN3AkNsO5dXaGvk=";
          };
          preConfigure = (old.preConfigure or "") + ''
            chmod +w externals_cache
            cp --no-preserve=mode ${
              super.fetchurl {
                url = "https://raw.githubusercontent.com/asterisk/third-party/master/pjproject/2.17/pjproject-2.17.tar.bz2";
                hash = "sha256-BLLrHw8BqgrRlFsWcXGENEilGqa3w+gGSW1DTxOhErc=";
              }
            } externals_cache/pjproject-2.17.tar.bz2
            chmod -w externals_cache
          '';
        });

        fractal = cfg-flakes.fractal.fractal-tray;

        # Fix for black screen on resume (remove lock screen animation during suspend)
        # MR !3742: https://gitlab.gnome.org/GNOME/gnome-shell/-/merge_requests/3742
        gnome-shell = super.gnome-shell.overrideAttrs (old: {
          patches = (old.patches or [ ]) ++ [
            (pkgs.fetchpatch {
              url = "https://gitlab.gnome.org/GNOME/gnome-shell/-/merge_requests/3742.patch";
              name = "gnome-shell-remove-lock-animation-on-suspend.patch";
              hash = "sha256-ZJ+Mq7VbYYZLC4/3iM9L7ZAiZX2FcrRZCOI2s7cSQCw=";
            })
          ];
        });

        # https://github.com/NixOS/nixpkgs/issues/408853
        winbox-quirk = super.winbox4.overrideAttrs (drv: {
          nativeBuildInputs = (drv.nativeBuildInputs or [ ]) ++ [ super.makeWrapper ];
          postFixup = ''
            wrapProgram $out/bin/WinBox --set "QT_QPA_PLATFORM" "xcb"
          '';
        });

        # NOTE: the GTK-file-chooser GSettings schema crash (Shotcut, AmneziaVPN,
        # ...) is fixed globally via GSETTINGS_SCHEMA_DIR in
        # modules/nixos/env-settings-linux-desktop.nix, not per-package here.

        arduino-ide = super.arduino-ide.overrideAttrs (old: {
          buildCommand = (old.buildCommand or "") + ''
                      arduino_ide_target="$(readlink "$out/bin/arduino-ide")"
                      rm "$out/bin/arduino-ide"
                      cat > "$out/bin/arduino-ide" <<EOF
            #!${super.runtimeShell}
            export LD_LIBRARY_PATH="${super.libxkbfile}/lib:''${LD_LIBRARY_PATH:+:''${LD_LIBRARY_PATH}}"
            exec "''${arduino_ide_target}" --no-sandbox --ozone-platform=x11 --disable-gpu --disable-gpu-sandbox "\$@"
            EOF
                      chmod 0755 "$out/bin/arduino-ide"
          '';
        });

        nix-apple-fonts = cfg-flakes.nix-apple-fonts.default;

        smfc = super.python3Packages.buildPythonApplication rec {
          pname = "smfc";
          version = "6.5.0";
          pyproject = true;

          src = super.fetchFromGitHub {
            owner = "petersulyok";
            repo = "smfc";
            tag = "v${version}";
            hash = "sha256-SkxV5hlNudEp+f+cysRgS623Ayibxp12nRYNuvSDRv4=";
          };

          build-system = [ super.python3Packages.setuptools ];
          dependencies = [ super.python3Packages.pyudev ];

          nativeBuildInputs = [ super.makeWrapper ];
          postFixup = ''
            wrapProgram $out/bin/smfc \
              --prefix LD_LIBRARY_PATH : ${super.lib.makeLibraryPath [ super.systemd ]}
          '';

          doCheck = false;

          meta = {
            description = "Supermicro Fan Control for Linux";
            homepage = "https://github.com/petersulyok/smfc";
            license = super.lib.licenses.gpl3Only;
            platforms = [ "x86_64-linux" ];
          };
        };

      }
    )
    (import ../../pkg/searxng/overlay.nix)
  ];
}
