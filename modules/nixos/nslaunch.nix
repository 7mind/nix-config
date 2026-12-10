{ config, lib, pkgs, ... }:

let
  inherit (lib) mkOption types;
  profiles = config.smind.nslaunch.profiles;
  namespaceFirejail = pkgs.firejail.overrideAttrs (old: {
    patches = (old.patches or [ ]) ++ [ ../../pkg/nslaunch/netns-resolved-parent.patch ];
  });

  mkLayout = backend: profileName: { slot, ... }:
    let
      legacy = slot == 0;
      tail = toString slot;
      family = if backend == "ts" then "tailscale" else "netbird";
      subnet = if backend == "ts" then "10.206.0" else "10.207.0";
      oldSubnet = if backend == "ts" then "10.205.0" else "10.203.0";
      address = endpoint: if legacy then "${oldSubnet}.${toString endpoint}" else "${subnet}.${toString (slot * 4 + endpoint)}";
    in
    rec {
      inherit backend legacy profileName family;
      instance = if legacy then "brave" else "ns-${profileName}";
      namespace = if legacy then "${backend}brave" else "${backend}-${profileName}";
      namespaceService = if legacy then "brave-${family}-namespace" else "nslaunch-${namespace}";
      tunnelInterface = if legacy then "${backend}-brave" else "${backend}-${tail}";
      hostInterface = if legacy then "veth-${namespace}" else "veth-${backend}-${tail}";
      hostAddress = address 1;
      namespaceAddress = address 2;
      firewallTable = if legacy then "brave_${family}" else "nslaunch_${backend}";
      port = if legacy then (if backend == "ts" then 41643 else 51821)
        else (if backend == "ts" then 41700 else 51900) + slot;
      desktop = if legacy then "brave-${family}" else "brave-${namespace}";
    };

  layoutsFor = backend: lib.mapAttrs (mkLayout backend) (lib.filterAttrs (_: profile: profile.${backend} != null) profiles);
  tsLayouts = layoutsFor "ts";
  nbLayouts = layoutsFor "nb";
  managedNbClients = lib.mapAttrsToList (_: layout: layout.instance) nbLayouts;
  policyLock = {
    service = "nslaunch-netbird-policy-lock";
    directory = "nslaunch-netbird-policy";
  };
  ordinaryClients = lib.filterAttrs (name: _: !lib.elem name managedNbClients) config.services.netbird.clients;
  entries = lib.mapAttrsToList (name: layout: {
    inherit layout;
    profile = profiles.${name};
    backend = import ./nslaunch-tailscale.nix { inherit config lib pkgs layout; profile = profiles.${name}; };
  }) tsLayouts ++ lib.mapAttrsToList (name: layout: {
    inherit layout;
    profile = profiles.${name};
    backend = import ./nslaunch-netbird.nix { inherit config lib pkgs layout ordinaryClients policyLock; profile = profiles.${name}; };
  }) nbLayouts;

  # OpenSSH's ordinary config can otherwise reuse a host-network ControlMaster.
  # Keep the shim in PATH for commands such as mosh that invoke ssh themselves.
  isolatedSsh = pkgs.writeShellScriptBin "ssh" ''
    exec ${lib.getExe' pkgs.openssh "ssh"} -o ControlPath=none "$@"
  '';

  launchCase = { layout, profile, backend }:
    let
      inherit (layout) profileName namespace desktop legacy;
      inherit (backend) daemon;
      kind = layout.backend;
      profileDir = if legacy then "Brave-Browser-NetBird" else "Brave-Browser-nslaunch-${profileName}";
      archive = profile.brave.certificateArchive;
    in ''
      ${lib.escapeShellArg "${kind}/${profileName}"})
        shift 2
        if [[ $(id -un) != ${lib.escapeShellArg profile.user} ]]; then
          echo ${lib.escapeShellArg "nslaunch ${kind} ${profileName} must run as ${profile.user}, not root or another user"} >&2
          exit 1
        fi
        if ! systemctl is-active --quiet ${layout.namespaceService}.service \
          || ! systemctl is-active --quiet ${daemon}.service; then
          echo ${lib.escapeShellArg "The namespace or VPN daemon is not active; check sudo nsmaint ${kind} ${profileName} status"} >&2
          exit 1
        fi
        jail=(/run/wrappers/bin/firejail --quiet --noprofile --netns=${namespace}
          --blacklist=/run/nscd --blacklist=/run/systemd/resolve/io.systemd.Resolve
          --blacklist=/run/dbus/system_bus_socket --)
        export PATH="${isolatedSsh}/bin:$PATH"
        if [[ $1 == brave ]]; then
          shift
          browser_profile="''${XDG_CONFIG_HOME:-''${HOME:?HOME must be set}/.config}/BraveSoftware/${profileDir}"
          mkdir -p -- "$browser_profile"
          # shellcheck source=/dev/null
          source ${../../pkg/nslaunch/brave-isolated-instance.sh}
          acquire_isolated_instance_lock "$browser_profile" ${namespace} "$$"
          prepare=()
          ${lib.optionalString (archive != null) ''
            prepare=(${lib.getExe pkgs.python3} ${../../pkg/nslaunch/brave-profile-ca-import.py} --managed
              --user-data-dir "$browser_profile" --archive ${lib.escapeShellArg archive.path}
              --archive-sha256 ${lib.escapeShellArg archive.sha256} --launch)
          ''}
          exec "''${prepare[@]}" "''${jail[@]}" ${lib.getExe profile.brave.package} \
            --user-data-dir="$browser_profile" --profile-directory=Default --class=${desktop} --name=${desktop} "$@"
        fi
        exec "''${jail[@]}" "$@"
        ;;
    '';
  launch = pkgs.writeShellApplication {
    name = "nslaunch";
    runtimeInputs = [ pkgs.coreutils pkgs.systemd pkgs.util-linux pkgs.openssl ];
    text = ''
      if [[ $# == 1 && ( $1 == --help || $1 == -h ) ]]; then
        echo 'Usage: nslaunch ts|nb PROFILE COMMAND [ARGS...]'
        exit 0
      fi
      if [[ $# -lt 3 || -z $3 ]]; then
        echo 'Usage: nslaunch ts|nb PROFILE COMMAND [ARGS...]' >&2
        exit 2
      fi
      case "$1/$2" in
        ${lib.concatMapStrings launchCase entries}
        *) printf 'nslaunch: no namespace for %q %q\n' "$1" "$2" >&2; exit 2 ;;
      esac
    '';
  };
  maintain = pkgs.writeShellApplication {
    name = "nsmaint";
    runtimeInputs = [ pkgs.systemd ];
    text = ''
      if [[ $# -lt 3 || -z $3 ]]; then
        echo 'Usage: sudo nsmaint ts|nb PROFILE OPERATION [ARGS...]' >&2
        exit 2
      fi
      if [[ $EUID -ne 0 ]]; then echo 'Run nsmaint with sudo' >&2; exit 1; fi
      case "$1/$2" in
        ${lib.concatMapStrings ({ layout, backend, ... }: ''
          ${lib.escapeShellArg "${layout.backend}/${layout.profileName}"})
            shift 2
            ${backend.maintenance}
            ;;
        '') entries}
        *) printf 'nsmaint: no namespace for %q %q\n' "$1" "$2" >&2; exit 2 ;;
      esac
    '';
  };
  desktopItem = { layout, ... }: pkgs.makeDesktopItem {
    name = layout.desktop;
    desktopName = "Brave — ${layout.profileName} (${if layout.backend == "ts" then "Tailscale" else "NetBird"})";
    genericName = "Isolated web browser";
    exec = "${lib.getExe launch} ${layout.backend} ${layout.profileName} brave %U";
    icon = "brave-browser";
    categories = [ "Network" "WebBrowser" ];
    startupWMClass = layout.desktop;
    terminal = false;
  };
  slots = lib.mapAttrsToList (_: profile: profile.slot) profiles;
  mergeEntries = select: lib.mkMerge (map ({ backend, ... }: select backend) entries);
in
{
  options.smind.nslaunch.profiles = mkOption {
    default = { };
    description = "Named fail-closed namespace profiles. NetBird and Tailscale enrollment is independent for each profile and backend.";
    type = types.attrsOf (types.submodule {
      options = {
        user = mkOption {
          type = types.str;
          description = "Desktop account that may launch commands through this profile.";
        };
        slot = mkOption {
          type = types.ints.between 0 63;
          description = "Stable, unique link allocation on this host. Slot 0 preserves the original Brave namespace and on-disk identities; use slots 1–63 for new profiles.";
        };
        ts = mkOption {
          default = null;
          description = "Tailscale backend settings; null disables it for this profile.";
          type = types.nullOr (types.submodule {
            options = {
              authKeyFile = mkOption {
                type = types.strMatching "/.*";
                description = "Absolute runtime path to a preauth key, used only until enrolled.";
              };
              exitNode = mkOption {
                type = types.nonEmptyStr;
                description = "Configured Tailscale exit node name or address.";
              };
            };
          });
        };
        nb = mkOption {
          default = null;
          description = "NetBird backend settings; null disables it for this profile.";
          type = types.nullOr (types.submodule {
            options = {
              managementUrl = mkOption {
                type = types.strMatching "https://.+";
                description = "HTTPS URL of the NetBird management server.";
              };
              exitNetwork = mkOption {
                type = types.nonEmptyStr;
                description = "NetBird exit network ID for this profile.";
              };
            };
          });
        };
        brave.package = lib.mkPackageOption pkgs "brave" { };
        brave.certificateArchive = mkOption {
          default = null;
          description = "Optional approved CA archive imported only into this profile's Brave data.";
          type = types.nullOr (types.submodule {
            options = {
              path = mkOption {
                type = types.strMatching "/.*";
                description = "Absolute runtime path of the archive.";
              };
              sha256 = mkOption {
                type = types.strMatching "[a-f0-9]{64}";
                description = "SHA-256 of the approved archive.";
              };
            };
          });
        };
      };
    });
  };

  config = lib.mkIf (profiles != { }) {
    assertions = [ {
      assertion = lib.length slots == lib.length (lib.unique slots);
      message = "nslaunch profile slots must be unique on each host.";
    } ] ++ lib.mapAttrsToList (name: profile: {
      assertion = builtins.match "[a-z0-9][a-z0-9-]{0,23}" name != null
        && (profile.ts != null || profile.nb != null)
        && (config.users.users.${profile.user}.isNormalUser or false);
      message = "nslaunch profile ${name} needs a valid name, a normal user and at least one backend.";
    }) profiles;
    programs.firejail.enable = true;
    security.wrappers.firejail.source = lib.mkForce (lib.getExe namespaceFirejail);
    environment.systemPackages = [ launch maintain ] ++ map desktopItem entries;
    environment.etc = mergeEntries (backend: backend.namespaceConfig.environment.etc);
    networking = mergeEntries (backend: backend.namespaceConfig.networking);
    services.netbird.clients = mergeEntries (backend: backend.config.services.netbird.clients or { });
    systemd.network.networks = mergeEntries (backend: backend.namespaceConfig.systemd.network.networks);
    systemd.services = lib.mkMerge [
      (mergeEntries (backend: backend.namespaceConfig.systemd.services // backend.config.systemd.services))
      (lib.mkIf (nbLayouts != { }) {
        ${policyLock.service} = {
          description = "Own the shared NetBird policy lock directory";
          serviceConfig = {
            Type = "oneshot";
            ExecStart = "${pkgs.coreutils}/bin/true";
            RemainAfterExit = true;
            RuntimeDirectory = policyLock.directory;
            RuntimeDirectoryMode = "0700";
            # Keep the same lock inode even if the owner restarts during a login.
            RuntimeDirectoryPreserve = "yes";
          };
        };
      })
    ];
    systemd.timers = mergeEntries (backend: backend.config.systemd.timers);
    system.build.nslaunch = launch;
    system.build.nsmaint = maintain;
  };
}
