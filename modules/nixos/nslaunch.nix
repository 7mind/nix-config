{ config, lib, pkgs, ... }:

let
  inherit (lib) mkOption types;
  profiles = config.smind.nslaunch.profiles;
  dynamicCfg = config.smind.nslaunch.dynamic;
  appCatalogCfg = config.smind.nslaunch.appCatalog;
  nslaunchEnabled = profiles != { } || dynamicCfg.enable;
  dynamicSocketPath = "/run/nslaunch-dynamic/control.sock";
  desktopPermissions = {
    audio = lib.mkEnableOption "access to the session PulseAudio socket, including microphone and playback";
    camera = lib.mkEnableOption "access to direct V4L2 capture devices available to the desktop user";
    downloads = mkOption {
      type = types.nullOr (types.strMatching "/.+");
      default = null;
      description = "Absolute host directory to mount read-write at Downloads in this application's sandbox home.";
    };
  };
  permissionArgs = permissions: lib.escapeShellArgs (
    lib.optional permissions.audio "--audio" ++ lib.optional permissions.camera "--camera"
    ++ lib.optionals (permissions.downloads != null) [ "--downloads" permissions.downloads ]
  );
  mountList = types.listOf (types.submodule {
    options = {
      source = mkOption {
        type = types.strMatching "/.+";
        description = "Absolute host path to an existing regular file or directory.";
      };
      target = mkOption {
        type = types.strMatching "/mnt(/[^/]+)+";
        description = "Normalized destination below /mnt in the isolated filesystem.";
      };
    };
  });
  mountArgs = mounts: lib.escapeShellArgs (
    lib.concatMap (mount: [ "--ro-mount" mount.source mount.target ]) mounts.readOnly
    ++ lib.concatMap (mount: [ "--rw-mount" mount.source mount.target ]) mounts.readWrite
  );
  namespaceFirejail = pkgs.firejail.overrideAttrs (old: {
    patches = (old.patches or [ ]) ++ [ ../../pkg/nslaunch/netns-resolved-parent.patch ];
  });
  sandboxTools = pkgs.buildEnv {
    name = "nslaunch-sandbox-tools";
    paths = [ pkgs.bash pkgs.coreutils pkgs.dconf pkgs.openssl ];
    pathsToLink = [ "/bin" ];
  };
  sandboxSources = lib.fileset.toSource {
    root = ../../pkg/nslaunch;
    fileset = lib.fileset.unions [
      ../../pkg/nslaunch/app-sandbox.py
      ../../pkg/nslaunch/nslaunch_status.py
      ../../pkg/nslaunch/desktop_links.py
      ../../pkg/nslaunch/desktop_portal.py
      ../../pkg/nslaunch/desktop_portal_paths.py
      ../../pkg/nslaunch/desktop_files.py
      ../../pkg/nslaunch/nslaunch_state.py
      ../../pkg/nslaunch/dynamicd.py
      ../../pkg/nslaunch/ssh_tunnel.py
      ../../pkg/nslaunch/tailscale-control.py
      ../../pkg/nslaunch/wireguard-control.py
      ../../pkg/nslaunch/wireguard_desktop.py
    ];
  };
  desktopLinks = "${lib.getExe pkgs.python3} ${sandboxSources}/desktop_links.py";
  portalPython = pkgs.python3.withPackages (ps: [ ps.pygobject3 ]);
  desktopPortal = "${lib.getExe portalPython} ${sandboxSources}/desktop_portal.py";
  portalLinkOpener = pkgs.writeShellScript "nslaunch-portal-link-opener" ''
    unset LD_LIBRARY_PATH LD_PRELOAD PYTHONHOME PYTHONPATH
    exec ${desktopPortal} open -- "$@"
  '';
  linkOpener = pkgs.writeShellScript "nslaunch-link-opener" ''
    unset LD_LIBRARY_PATH LD_PRELOAD PYTHONHOME PYTHONPATH
    exec ${desktopLinks} open -- "$@"
  '';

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
  backendNames = { ts = "Tailscale"; nb = "NetBird"; wg = "WireGuard"; };
  entries = lib.mapAttrsToList (name: layout: {
    inherit layout;
    profile = profiles.${name};
    backend = import ./nslaunch-tailscale.nix { inherit config lib pkgs layout; profile = profiles.${name}; };
  }) tsLayouts ++ lib.mapAttrsToList (name: layout: {
    inherit layout;
    profile = profiles.${name};
    backend = import ./nslaunch-netbird.nix { inherit config lib pkgs layout ordinaryClients policyLock; profile = profiles.${name}; };
  }) nbLayouts ++ lib.mapAttrsToList (name: profile:
    let
      layout = rec {
        backend = "wg";
        profileName = name;
        namespace = "wg-${name}";
        namespaceService = "nslaunch-${namespace}";
        tunnelInterface = "wg-${toString profile.slot}";
        desktop = "brave-${namespace}";
      };
    in {
      inherit layout profile;
      backend = import ./nslaunch-wireguard.nix { inherit lib pkgs layout profile; };
    }) (lib.filterAttrs (_: profile: profile.wg != null) profiles);

  gnomeSchemas = pkgs.glib.makeSchemaPath pkgs.gsettings-desktop-schemas
    "gsettings-desktop-schemas-${pkgs.gsettings-desktop-schemas.version}";
  braveIconFor = pkg: "${pkg}/share/icons/hicolor/128x128/apps/brave-browser.png";
  braveIcon = profile: braveIconFor profile.brave.package;
  desktopApps = lib.mapAttrs (_: profile: {
    brave = {
      app = "Brave";
      icon = braveIcon profile;
      inherit (profile) trayColor;
      panelIcon = true;
      showWhileVisible = true;
      reopenHidden = false;
      source = "declarative";
      permissions = profile.brave.permissions;
    };
  } // lib.mapAttrs (_: app: {
    app = app.name;
    inherit (app) icon permissions;
    inherit (profile) trayColor;
    panelIcon = app.gnomeRestoreIcon;
    showWhileVisible = app.gnomeShowIconWhileVisible;
    reopenHidden = app.gnomeReopenHidden;
    source = "declarative";
  }) profile.apps) profiles;
  appCatalogData = {
    brave = {
      name = "Brave";
      icon = braveIconFor dynamicCfg.brave.package;
      executable = lib.getExe dynamicCfg.brave.package;
      defaultPermissions = dynamicCfg.brave.permissions;
      readOnlyMounts = [ ];
      browserSignIn = null;
      gnomeAppearance = true;
      panelIcon = true;
      showWhileVisible = true;
      reopenHidden = false;
      mimeTypes = [ ];
      startHiddenArgs = [ ];
    };
  } // lib.mapAttrs (_: app: {
    inherit (app) name icon browserSignIn gnomeAppearance mimeTypes startHiddenArgs;
    executable = lib.getExe app.package;
    defaultPermissions = app.permissions;
    readOnlyMounts = app.mounts.readOnly;
    panelIcon = app.gnomeRestoreIcon;
    showWhileVisible = app.gnomeShowIconWhileVisible;
    reopenHidden = app.gnomeReopenHidden;
  }) appCatalogCfg;
  declarativeProfileSummaries = lib.mapAttrsToList (name: profile: {
    inherit name;
    inherit (profile) user trayColor shareDownloads;
    downloadsPath = "${config.users.users.${profile.user}.home}/Downloads";
    mounts = {
      readOnly = profile.mounts.readOnly;
      readWrite = profile.mounts.readWrite;
    };
    source = "declarative";
    tailscale = profile.ts != null;
    netbird = profile.nb != null;
    wireguard = profile.wg != null;
    nordvpn = profile.wg != null && profile.wg.nordvpn;
    apps = lib.concatMap ({ layout, ... }: lib.mapAttrsToList (appId: app: {
      profile = name;
      inherit (layout) backend namespace;
      inherit appId;
      inherit (app) app icon trayColor;
      permissions = if appId == "brave" then profile.brave.permissions else profile.apps.${appId}.permissions;
      autostart = if appId == "brave" then profile.brave.autostart.enable else profile.apps.${appId}.autostart.enable;
      startHidden = if appId == "brave" then profile.brave.autostart.startHidden else profile.apps.${appId}.autostart.startHidden;
    }) desktopApps.${name}) (lib.filter ({ layout, ... }: layout.profileName == name) entries);
  }) profiles;
  manifest = pkgs.writeText "nslaunch-manifest.json" (builtins.toJSON {
    declarativeProfiles = declarativeProfileSummaries;
    restoreApps = desktopApps;
    appCatalog = appCatalogData;
    dynamic = {
      inherit (dynamicCfg) enable users;
      enabled = dynamicCfg.enable;
      socketPath = dynamicSocketPath;
      tsEnabled = dynamicCfg.ts != null;
      wgEnabled = dynamicCfg.wg != null;
      nordvpn = dynamicCfg.wg != null && dynamicCfg.wg.nordvpn;
      sshEnabled = dynamicCfg.ssh != null;
      sshDefaultDns = if dynamicCfg.ssh != null then dynamicCfg.ssh.defaultDns else "1.1.1.1";
      sshBin = lib.getExe' pkgs.openssh "ssh";
      sshKeyscanBin = lib.getExe' pkgs.openssh "ssh-keyscan";
      sshKeygenBin = lib.getExe' pkgs.openssh "ssh-keygen";
    };
    launchBin = "/run/current-system/sw/bin/nslaunch";
  });
  dynamicdConfig = pkgs.writeText "nslaunch-dynamicd.json" (builtins.toJSON {
    socketPath = dynamicSocketPath;
    stateDir = "/var/lib/nslaunch-dynamic";
    runtimeDir = "/run/nslaunch-dynamic";
    netnsEtcDir = "/etc/netns";
    hostName = config.networking.hostName;
    allowedUsers = dynamicCfg.users;
    declarativeNames = lib.attrNames profiles;
    slotMin = dynamicCfg.slotRange.min;
    slotMax = dynamicCfg.slotRange.max;
    maxPerUser = dynamicCfg.maxSandboxesPerUser;
    tailscaleBin = lib.getExe pkgs.tailscale;
    tailscaledUnitPrefix = "nslaunch-dyn-tailscaled@";
    ts = if dynamicCfg.ts == null then null else {
      inherit (dynamicCfg.ts) authKeyFile defaultExitNode;
      bootstrapResolver = "1.1.1.1";
    };
    wg = dynamicCfg.wg;
    ssh = dynamicCfg.ssh;
  });
  dynTailscaledRunner = pkgs.writeShellScript "nslaunch-dyn-tailscaled" ''
    set -euo pipefail
    name=$1
    # shellcheck disable=SC1090
    source "/run/nslaunch-dynamic/ts-''${name}/daemon.env"
    exec ${pkgs.tailscale}/bin/tailscaled \
      --statedir="$STATE_DIR" --state="$STATE_DIR/tailscaled.state" \
      --socket="$SOCKET" --tun="$TUN" --port="$PORT"
  '';
  braveRelativeDir = ".config/BraveSoftware/Brave-Browser";
  guestBraveDir = "/home/sandbox/${braveRelativeDir}";
  guestArchive = "/run/nslaunch/brave-ca-archive";
  legacyBraveName = profile: if profile.slot == 0 then "Brave-Browser-NetBird" else "Brave-Browser-nslaunch-${profile.profileName}";
  storageFunctions = ''
    nslaunch_data_dir() {
      local data_home="''${XDG_DATA_HOME:-}"
      if [[ $data_home != /* ]]; then data_home="''${HOME:?HOME must be set}/.local/share"; fi
      printf '%s/nslaunch\n' "$data_home"
    }
    sandbox_home() {
      printf '%s/profiles/%s/home\n' "$(nslaunch_data_dir)" "$1"
    }
    legacy_config_dir() {
      local config_home="''${XDG_CONFIG_HOME:-}"
      if [[ $config_home != /* ]]; then config_home="''${HOME:?HOME must be set}/.config"; fi
      printf '%s/%s\n' "$config_home" "$1"
    }
    legacy_brave_dir() {
      legacy_config_dir "BraveSoftware/$1"
    }
  '';
  appEntryManifest = pkgs.writeText "nslaunch-profiles.inc" (lib.concatMapStrings ({ layout, profile, ... }: ''
    { ${builtins.toJSON layout.namespace}, ${builtins.toJSON profile.user}, ${builtins.toJSON "/run/netns/${layout.namespace}"} },
  '') entries);
  enterNetns = pkgs.pkgsStatic.stdenv.mkDerivation {
    name = "nslaunch-enter-netns";
    dontUnpack = true;
    buildPhase = ''
      cp ${appEntryManifest} profiles.inc
      $CC -std=c17 -Wall -Wextra -Werror -I. ${../../pkg/nslaunch/enter-netns.c} -o nslaunch-enter-netns
    '';
    installPhase = ''
      install -Dm755 nslaunch-enter-netns "$out/bin/nslaunch-enter-netns"
    '';
  };

  # OpenSSH's ordinary config can otherwise reuse a host-network ControlMaster.
  # Keep the shim in PATH for commands such as mosh that invoke ssh themselves.
  isolatedSsh = pkgs.writeShellScriptBin "ssh" ''
    exec ${lib.getExe' pkgs.openssh "ssh"} -o ControlPath=none "$@"
  '';

  launchCase = { layout, profile, backend }:
    let
      inherit (layout) profileName namespace desktop;
      inherit (backend) daemon;
      kind = layout.backend;
      profileDir = legacyBraveName { inherit (profile) slot; inherit profileName; };
      archive = profile.brave.certificateArchive;
      profileBrowsers = [ "brave" ] ++ lib.filter (b: lib.hasAttr b profile.apps) [ "chromium" "firefox" ];
      signInApps = lib.filterAttrs (_: app: app.browserSignIn != null) profile.apps;
      browserCallbackRoutes =
        let routes = lib.mapAttrsToList (appId: app: "${app.browserSignIn}-callback:${appId}") signInApps;
        in if routes == [ ] then "none" else lib.concatStringsSep "," routes;
      profileDownloads = "${config.users.users.${profile.user}.home}/Downloads";
      defaultDownloadsArg = permissions:
        lib.optionalString (profile.shareDownloads && permissions.downloads == null)
          (lib.escapeShellArgs [ "--downloads-try" profileDownloads ]);
      appCases = lib.concatStringsSep "\n" (lib.mapAttrsToList (name: app:
        let
          appLinkRoutes =
            if app.browserSignIn != null then
              lib.concatStringsSep "," (map (b: "${app.browserSignIn}-web:${b}") profileBrowsers)
            else if lib.elem name [ "chromium" "firefox" ] then
              browserCallbackRoutes
            else
              "none";
        in ''
        ${lib.escapeShellArg name})
          shift
          app_hidden_args=()
          ${lib.optionalString (app.startHiddenArgs != [ ]) ''
            if [[ $start_hidden == true ]]; then
              app_hidden_args=(${lib.escapeShellArgs app.startHiddenArgs})
            fi
          ''}
          if [[ $network_only == true ]]; then
            run_network_app ${profileName} ${kind} ${lib.escapeShellArg name} ${lib.escapeShellArg app.name} \
              ${lib.getExe app.package} "''${app_hidden_args[@]}" "$@"
          fi
          ${lib.optionalString (app.legacyConfigDir != null) ''
            target="$(sandbox_home ${profileName})/.config/"${lib.escapeShellArg app.legacyConfigDir}
            source=$(legacy_config_dir ${lib.escapeShellArg app.legacyConfigDir})
            if [[ ! -d $target && ( -e $source || -L $source ) ]]; then
              echo 'nslaunch: close the old application and run nsmaint migrate-app ${profileName} ${name} first' >&2
              exit 1
            fi
          ''}
          run_app ${profileName} ${kind} ${namespace} ${lib.escapeShellArg name} ${lib.escapeShellArg app.name} \
            ${lib.boolToString app.gnomeAppearance} ${lib.escapeShellArg appLinkRoutes} \
            ${permissionArgs app.permissions} ${defaultDownloadsArg app.permissions} ${mountArgs (profile.mounts // {
              readOnly = profile.mounts.readOnly ++ app.mounts.readOnly;
            })} "''${invocation_mounts[@]}" -- ${lib.getExe app.package} "''${app_hidden_args[@]}" "$@"
          exit 0
          ;;
      '') profile.apps);
    in ''
      ${lib.escapeShellArg "${kind}/${profileName}"})
        shift 2
        if [[ $(id -un) != ${lib.escapeShellArg profile.user} ]]; then
          echo ${lib.escapeShellArg "nslaunch ${kind} ${profileName} must run as ${profile.user}, not root or another user"} >&2
          exit 1
        fi
        ${lib.optionalString profile.unconfined "network_only=true"}
        if [[ $network_only == true && ''${#invocation_mounts[@]} -ne 0 ]]; then
          echo 'nslaunch: mount flags require filesystem isolation' >&2
          exit 2
        fi
        if ! systemctl is-active --quiet ${layout.namespaceService}.service${
          lib.optionalString (daemon != layout.namespaceService) " || ! systemctl is-active --quiet ${daemon}.service"
        }; then
          echo ${lib.escapeShellArg "The namespace or VPN daemon is not active; check sudo nsmaint ${kind} ${profileName} status"} >&2
          exit 1
        fi
        jail=(/run/wrappers/bin/firejail --quiet --noprofile --netns=${namespace}
          --blacklist=/run/nscd --blacklist=/run/systemd/resolve/io.systemd.Resolve
          --blacklist=/run/dbus/system_bus_socket --)
        ${lib.optionalString (appCases != "") ''
          case "$1" in
            ${appCases}
          esac
        ''}
        if [[ $1 == brave ]]; then
          shift
          if [[ $network_only == true ]]; then
            browser_profile="$(nslaunch_data_dir)/network-only/${kind}/${profileName}/brave"
            install -d -m 0700 -- "$browser_profile"
            ${lib.optionalString (archive != null) "browser_archive=${lib.escapeShellArg archive.path}"}
          else
            browser_profile="$(sandbox_home ${profileName})/${braveRelativeDir}"
            legacy_profile=$(legacy_brave_dir ${profileDir})
            if [[ ! -d $browser_profile && ( -e $legacy_profile || -L $legacy_profile ) ]]; then
              echo 'nslaunch: close the old Brave instance and run nsmaint migrate-brave ${profileName} first' >&2
              exit 1
            fi
            browser_profile=${guestBraveDir}
            ${lib.optionalString (archive != null) "browser_archive=${guestArchive}"}
          fi
          prepare=()
          ${lib.optionalString (archive != null) ''
            prepare=(${lib.getExe pkgs.python3} ${../../pkg/nslaunch/brave-profile-ca-import.py} --managed
              --user-data-dir "$browser_profile" --archive "$browser_archive"
              --archive-sha256 ${lib.escapeShellArg archive.sha256} --launch)
          ''}
          browser=("''${prepare[@]}" ${lib.getExe profile.brave.package}
            --user-data-dir="$browser_profile" --profile-directory=Default --class=${desktop} --name=${desktop} "$@")
          if [[ $network_only == true ]]; then
            run_network_app ${profileName} ${kind} brave Brave "''${browser[@]}"
          fi
          run_app ${profileName} ${kind} ${namespace} brave Brave true \
            ${lib.escapeShellArg browserCallbackRoutes} \
            ${permissionArgs profile.brave.permissions} ${defaultDownloadsArg profile.brave.permissions} ${mountArgs profile.mounts} "''${invocation_mounts[@]}" \
            ${lib.optionalString (archive != null) "--certificate-archive ${lib.escapeShellArg archive.path}"} -- "''${browser[@]}"
          exit 0
        fi
        if (( ''${#invocation_mounts[@]} )); then
          echo 'nslaunch: mount flags require Brave or a declared application' >&2
          exit 2
        fi
        run_network "''${jail[@]}" "$@"
        ;;
    '';
  launch = pkgs.writeShellApplication {
    name = "nslaunch";
    runtimeInputs = [ pkgs.coreutils pkgs.systemd pkgs.util-linux pkgs.openssl pkgs.jq ];
    text = ''
      ${storageFunctions}
        gnome_setting() {
          timeout 2s ${lib.getExe' pkgs.glib.bin "gsettings"} --schemadir ${gnomeSchemas} get "$@"
        }
        run_network() {
          if [[ $portal_urls == true || $portal_files == true ]]; then
            echo 'nslaunch: portal experiments require an isolated app' >&2
            exit 2
          fi
          export PATH="${isolatedSsh}/bin:$PATH"
          exec "$@"
        }
        run_network_app() {
          local profile=$1 backend=$2 app_id=$3 app=$4
          local -a track_args=()
          shift 4
          if [[ $start_hidden == true ]]; then track_args+=(--start-hidden); fi
          if [[ ''${XDG_RUNTIME_DIR:-} == /* ]]; then
            run_network ${lib.getExe pkgs.python3} ${sandboxSources}/nslaunch_status.py track "''${track_args[@]}" \
              "$XDG_RUNTIME_DIR/nslaunch" "$profile" "$backend" "$app_id" "$app" -- "''${jail[@]}" "$@"
          fi
          run_network "''${jail[@]}" "$@"
        }
        run_app() (
          local profile=$1 backend=$2 namespace=$3 app_id=$4 app=$5 gnome_appearance=$6 link_routes=$7
          local profile_home app_tmp expected_netns scheme button_layout opener
          local -a desktop_args=() broker=() portal_wrapper=() link_flags=() portal_flags=()
          shift 7
          umask 077
          if [[ $portal_urls == true ]]; then
            if [[ $link_routes == none ]]; then
              echo 'nslaunch: URL portal requires a declared sign-in route' >&2
              return 2
            fi
            link_flags+=(--portal-urls)
            portal_flags+=(--urls)
            desktop_args+=(--portal-url-routes "$link_routes")
          fi
          if [[ $portal_files == true ]]; then
            portal_flags+=(--files)
            desktop_args+=(--portal-files)
          fi
          if (( ''${#portal_flags[@]} )); then
            portal_wrapper=(${desktopPortal} run --daemon ${lib.getExe' pkgs.dbus "dbus-daemon"} \
              --proxy ${lib.getExe pkgs.xdg-dbus-proxy} "''${portal_flags[@]}" --display-name "$app — $profile ($backend)" --)
          fi
          if [[ $start_hidden == true ]]; then
            desktop_args+=(--start-hidden)
          fi
          if [[ $gnome_appearance == true && :''${XDG_CURRENT_DESKTOP:-}: == *:GNOME:* ]]; then
            if scheme=$(gnome_setting org.gnome.desktop.interface color-scheme); then
              if [[ $scheme == "'prefer-dark'" ]]; then desktop_args+=(--gnome-dark); fi
            else
              echo 'nslaunch: could not read the GNOME color preference; using app defaults' >&2
            fi
            if button_layout=$(gnome_setting org.gnome.desktop.wm.preferences button-layout); then
              desktop_args+=(--gnome-title-bar "$button_layout" ${gnomeSchemas} ${pkgs.dconf.lib}/lib/gio/modules)
            else
              echo 'nslaunch: could not read the GNOME title-bar layout; using app defaults' >&2
            fi
          fi
          if [[ ''${XDG_RUNTIME_DIR:-} != /* ]]; then
            echo 'nslaunch: an absolute XDG_RUNTIME_DIR is required for sandboxed apps' >&2
            return 1
          fi
          app_tmp="$XDG_RUNTIME_DIR/nslaunch/$profile/tmp"
          profile_home=$(sandbox_home "$profile")
          mkdir -p -- "$app_tmp" "$profile_home"
          expected_netns=$(stat -Lc %i "/run/netns/$namespace")
          if [[ $link_routes != none ]]; then
            broker=(${desktopLinks} run "''${link_flags[@]}" "$0" "$backend" "$profile" "$link_routes" --)
            opener=${linkOpener}
            if [[ $portal_urls == true ]]; then opener=${portalLinkOpener}; fi
            desktop_args+=(--link-opener "$opener")
          fi
          exec "''${broker[@]}" "''${portal_wrapper[@]}" ${config.security.wrapperDir}/nslaunch-enter-netns "$namespace" \
            ${lib.getExe pkgs.python3} ${sandboxSources}/app-sandbox.py \
            --bwrap ${lib.getExe pkgs.bubblewrap} --home "$profile_home" --tmp "$app_tmp" \
            --netns-inode "$expected_netns" --namespace-config "/etc/netns/$namespace" \
            --bin-path ${sandboxTools}/bin --app-tag "$profile" "$backend" "$app_id" "$app" "''${desktop_args[@]}" "$@"
        )
      usage() {
        printf '%s\n' 'Usage: nslaunch [OPTIONS] ts|wg|nb|ssh PROFILE COMMAND [ARGS...]' \
          '  --unsandboxed               Use the VPN namespace and host filesystem' \
          '  --start-hidden              Start the application hidden/minimized to its panel icon' \
          '  --portal-urls               Try same-profile OpenURI for an app with sign-in routes' \
          '  --portal-files              Try read-only file selection through the desktop portal' \
          '  --ro-mount SOURCE TARGET    Share a host path read-only under /mnt' \
          '  --rw-mount SOURCE TARGET    Share a host path read-write under /mnt' \
          '  --mount-cwd                 Share the working directory at /mnt/cwd and start there'
      }
      network_only=false
      start_hidden=false
      portal_urls=false
      portal_files=false
      invocation_mounts=()
      while (( $# )); do
        case "$1" in
          --help|-h) usage; exit 0 ;;
          --unsandboxed) network_only=true; shift ;;
          --start-hidden) start_hidden=true; shift ;;
          --portal-urls) portal_urls=true; shift ;;
          --portal-files) portal_files=true; shift ;;
          --mount-cwd) invocation_mounts+=("$1"); shift ;;
          --ro-mount|--rw-mount)
            if (( $# < 3 )) || [[ $2 != /* || $3 != /* ]]; then
              printf 'nslaunch: %s requires absolute SOURCE and TARGET paths\n' "$1" >&2
              exit 2
            fi
            invocation_mounts+=("$1" "$2" "$3")
            shift 3
            ;;
          --) shift; break ;;
          -*) printf 'nslaunch: unknown option %q\n' "$1" >&2; exit 2 ;;
          *) break ;;
        esac
      done
      if [[ $# -lt 3 || -z $3 ]]; then
        usage >&2
        exit 2
      fi
      case "$1/$2" in
        ${lib.concatMapStrings launchCase entries}
        *)
          ${lib.optionalString dynamicCfg.enable ''
            dyn_backend=$1
            dyn_profile=$2
            dyn_cmd=$3
            if dyn_json=$(${lib.getExe pkgs.python3} ${sandboxSources}/nslaunch_state.py ${manifest} resolve-launch "$dyn_backend" "$dyn_profile" "$dyn_cmd"); then
              shift 2
              if [[ $network_only == true && ''${#invocation_mounts[@]} -ne 0 ]]; then
                echo 'nslaunch: mount flags require filesystem isolation' >&2
                exit 2
              fi
              dyn_ns=$(jq -r .namespace <<< "$dyn_json")
              if [[ ! -e "/run/netns/$dyn_ns" ]]; then
                printf 'The dynamic namespace %s is not active\n' "$dyn_ns" >&2
                exit 1
              fi
              jail=(/run/wrappers/bin/firejail --quiet --noprofile --netns="$dyn_ns"
                --blacklist=/run/nscd --blacklist=/run/systemd/resolve/io.systemd.Resolve
                --blacklist=/run/dbus/system_bus_socket --)
              dyn_mode=$(jq -r .mode <<< "$dyn_json")
              if [[ $dyn_mode == app ]]; then
                shift
                dyn_app_id=$(jq -r .appId <<< "$dyn_json")
                dyn_app_name=$(jq -r .appName <<< "$dyn_json")
                dyn_exe=$(jq -r .executable <<< "$dyn_json")
                dyn_is_brave=$(jq -r .isBrave <<< "$dyn_json")
                dyn_desktop=$(jq -r .desktopClass <<< "$dyn_json")
                dyn_appearance=$(jq -r .gnomeAppearance <<< "$dyn_json")
                dyn_link=$(jq -r .linkRoutes <<< "$dyn_json")
                dyn_hidden_args=()
                if [[ $start_hidden == true ]]; then
                  while IFS= read -r h_arg; do
                    [[ -n $h_arg ]] && dyn_hidden_args+=("$h_arg")
                  done < <(jq -r '.startHiddenArgs[]?' <<< "$dyn_json")
                fi
                if [[ $network_only == true ]]; then
                  if [[ $dyn_is_brave == true ]]; then
                    browser_profile="$(nslaunch_data_dir)/network-only/$dyn_backend/$dyn_profile/brave"
                    install -d -m 0700 -- "$browser_profile"
                    run_network_app "$dyn_profile" "$dyn_backend" brave Brave \
                      "$dyn_exe" --user-data-dir="$browser_profile" --profile-directory=Default \
                      --class="$dyn_desktop" --name="$dyn_desktop" "''${dyn_hidden_args[@]}" "$@"
                  fi
                  run_network_app "$dyn_profile" "$dyn_backend" "$dyn_app_id" "$dyn_app_name" "$dyn_exe" "''${dyn_hidden_args[@]}" "$@"
                fi
                dyn_extra=()
                if [[ $(jq -r '.permissions.audio // false' <<< "$dyn_json") == true ]]; then dyn_extra+=(--audio); fi
                if [[ $(jq -r '.permissions.camera // false' <<< "$dyn_json") == true ]]; then dyn_extra+=(--camera); fi
                if [[ $(jq -r 'if has("shareDownloads") then .shareDownloads else true end' <<< "$dyn_json") == true ]]; then
                  dyn_dl=$(jq -r '.downloadsPath // empty' <<< "$dyn_json")
                  if [[ -n $dyn_dl ]]; then dyn_extra+=(--downloads-try "$dyn_dl"); fi
                fi
                while IFS=$'\t' read -r m_src m_tgt; do
                  [[ -n $m_src ]] && dyn_extra+=(--ro-mount "$m_src" "$m_tgt")
                done < <(jq -r '.readOnlyMounts[]? | "\(.source)\t\(.target)"' <<< "$dyn_json")
                while IFS=$'\t' read -r m_src m_tgt; do
                  [[ -n $m_src ]] && dyn_extra+=(--rw-mount "$m_src" "$m_tgt")
                done < <(jq -r '.readWriteMounts[]? | "\(.source)\t\(.target)"' <<< "$dyn_json")
                if [[ $dyn_is_brave == true ]]; then
                  run_app "$dyn_profile" "$dyn_backend" "$dyn_ns" brave Brave true "$dyn_link" \
                    "''${dyn_extra[@]}" "''${invocation_mounts[@]}" -- \
                    "$dyn_exe" --user-data-dir=${guestBraveDir} --profile-directory=Default \
                    --class="$dyn_desktop" --name="$dyn_desktop" "''${dyn_hidden_args[@]}" "$@"
                else
                  run_app "$dyn_profile" "$dyn_backend" "$dyn_ns" "$dyn_app_id" "$dyn_app_name" \
                    "$dyn_appearance" "$dyn_link" "''${dyn_extra[@]}" "''${invocation_mounts[@]}" -- \
                    "$dyn_exe" "''${dyn_hidden_args[@]}" "$@"
                fi
                exit 0
              fi
              if (( ''${#invocation_mounts[@]} )); then
                echo 'nslaunch: mount flags require Brave or a declared application' >&2
                exit 2
              fi
              run_network "''${jail[@]}" "$@"
            fi
          ''}
          printf 'nslaunch: no namespace for %q %q\n' "$1" "$2" >&2; exit 2
          ;;
      esac
    '';
  };
  maintain = pkgs.writeShellApplication {
    name = "nsmaint";
    runtimeInputs = [ pkgs.systemd pkgs.coreutils ];
    text = ''
      ${storageFunctions}
      migrate_profile() {
        local owner=$1 source=$2 destination=$3
        if [[ $(id -un) != "$owner" || $EUID -eq 0 ]]; then
          echo 'Run profile migration as the profile owner, without sudo' >&2
          exit 1
        fi
        umask 077
        mkdir -p -- "''${destination%/*}"
        exec ${lib.getExe pkgs.python3} ${../../pkg/nslaunch/chromium-profile-migrate.py} "$source" "$destination"
      }
      if [[ $# == 1 && $1 == desktop-profiles ]]; then
        exec ${lib.getExe pkgs.python3} ${sandboxSources}/nslaunch_state.py ${manifest} desktop-profiles
      fi
      if [[ $# == 1 && $1 == catalog ]]; then
        exec ${lib.getExe pkgs.python3} ${sandboxSources}/nslaunch_state.py ${manifest} catalog
      fi
      if [[ $# == 1 && $1 == ssh-hosts ]]; then
        exec ${lib.getExe pkgs.python3} ${sandboxSources}/nslaunch_state.py ${manifest} ssh-hosts
      fi
      if [[ $# == 1 && $1 == autostart ]]; then
        exec ${lib.getExe pkgs.python3} ${sandboxSources}/nslaunch_state.py ${manifest} autostart
      fi
      if [[ $# -ge 1 && $1 == dynamic ]]; then
        shift
        exec ${lib.getExe pkgs.python3} ${sandboxSources}/nslaunch_state.py ${manifest} dynamic "$@"
      fi
      if [[ $# == 4 && $1 == stop-app ]]; then
        if [[ ''${XDG_RUNTIME_DIR:-} != /* ]]; then
          echo '{"error":"an absolute XDG_RUNTIME_DIR is required"}'
          exit 1
        fi
        exec ${lib.getExe pkgs.python3} ${sandboxSources}/nslaunch_state.py ${manifest} stop-app \
          "$XDG_RUNTIME_DIR/nslaunch" "$2" "$3" "$4"
      fi
      if [[ $# -ge 1 && ( $1 == desktop-apps || $1 == desktop-restorable || $1 == desktop-restore-state ) ]]; then
        if [[ ''${XDG_RUNTIME_DIR:-} != /* ]]; then
          echo 'nsmaint: an absolute XDG_RUNTIME_DIR is required for sandbox activity' >&2
          exit 1
        fi
        if [[ $1 == desktop-apps && $# == 1 ]]; then
          exec ${lib.getExe pkgs.python3} ${sandboxSources}/nslaunch_status.py running "$XDG_RUNTIME_DIR/nslaunch"
        fi
        if [[ $1 == desktop-restorable && $# -ge 2 ]]; then
          shift
          exec ${lib.getExe pkgs.python3} ${sandboxSources}/nslaunch_status.py restorable "$XDG_RUNTIME_DIR/nslaunch" ${manifest} -- "$@"
        fi
        if [[ $1 == desktop-restore-state ]]; then
          shift
          exec ${lib.getExe pkgs.python3} ${sandboxSources}/nslaunch_status.py restore-state "$XDG_RUNTIME_DIR/nslaunch" ${manifest} -- "$@"
        fi
        echo 'Usage: nsmaint desktop-apps | desktop-restorable PID [PID...] | desktop-restore-state [PID...]' >&2
        exit 2
      fi
      if [[ $# == 2 && $1 == migrate-brave ]]; then
        case "$2" in
          ${lib.concatStringsSep "\n" (lib.mapAttrsToList (profileName: profile: ''
            ${lib.escapeShellArg profileName})
              migrate_profile ${lib.escapeShellArg profile.user} \
                "$(legacy_brave_dir ${legacyBraveName { inherit (profile) slot; inherit profileName; }})" \
                "$(sandbox_home ${profileName})/${braveRelativeDir}"
              ;;
          '') profiles)}
          *) echo 'nsmaint: unknown Brave profile' >&2; exit 2 ;;
        esac
      fi
      if [[ $# == 3 && $1 == migrate-app ]]; then
        case "$2/$3" in
          ${lib.concatStringsSep "\n" (lib.concatLists (lib.mapAttrsToList (profileName: profile:
            lib.mapAttrsToList (name: app: ''
              ${lib.escapeShellArg "${profileName}/${name}"})
                migrate_profile ${lib.escapeShellArg profile.user} \
                  "$(legacy_config_dir ${lib.escapeShellArg app.legacyConfigDir})" \
                  "$(sandbox_home ${profileName})/.config/"${lib.escapeShellArg app.legacyConfigDir}
                ;;
            '') (lib.filterAttrs (_: app: app.legacyConfigDir != null) profile.apps)
          ) profiles))}
          *) echo 'nsmaint: unknown app migration' >&2; exit 2 ;;
        esac
      fi
      if [[ $# -ge 3 && ( $1 == ts || $1 == wg || $1 == ssh ) && $3 == desktop ]]; then
        case "$1/$2" in
          ${lib.concatMapStrings ({ layout, backend, ... }: ''
            ${lib.escapeShellArg "${layout.backend}/${layout.profileName}"})
              shift 3
              ${backend.desktopControl}
              ;;
          '') (lib.filter ({ backend, ... }: (backend.desktopControl or "") != "") entries)}
          *)
            ${lib.optionalString dynamicCfg.enable ''
              backend_arg=$1
              profile_arg=$2
              shift 3
              exec ${lib.getExe pkgs.python3} ${sandboxSources}/nslaunch_state.py ${manifest} vpn "$backend_arg" "$profile_arg" "$@"
            ''}
            echo '{"error":"Desktop VPN controls are not enabled for this profile"}'; exit 2
            ;;
        esac
      fi
      if [[ $# -lt 3 || -z $3 ]]; then
        printf '%s\n' 'Usage: sudo nsmaint ts|wg|nb PROFILE OPERATION [ARGS...]' \
          '       nsmaint migrate-brave PROFILE (without sudo)' \
          '       nsmaint migrate-app PROFILE APP (without sudo)' \
          '       nsmaint ts PROFILE desktop status|connect|disconnect|select-exit [ID]' \
          '       nsmaint wg PROFILE desktop status|countries|exits COUNTRY|select-exit COUNTRY HOSTNAME' \
          '       nsmaint ssh PROFILE desktop status|hosts|connect|disconnect|reconnect|set-host HOST [DNS]|inspect-host-key [HOST]|trust-host-key [HOST]' >&2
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
  desktopItem = { layout, profile, ... }: pkgs.makeDesktopItem {
    name = layout.desktop;
    desktopName = "Brave — ${layout.profileName} (${backendNames.${layout.backend}})";
    genericName = if profile.unconfined then "VPN web browser" else "Isolated web browser";
    exec = "${lib.getExe launch} ${layout.backend} ${layout.profileName} brave %U";
    icon = braveIcon profile;
    categories = [ "Network" "WebBrowser" ];
    startupWMClass = layout.desktop;
    terminal = false;
  };
  appDesktopItems = { layout, profile, ... }: lib.mapAttrsToList (name: app: pkgs.makeDesktopItem {
    name = "nslaunch-${layout.backend}-${layout.profileName}-${name}";
    desktopName = "${app.name} — ${layout.profileName} (${backendNames.${layout.backend}})";
    exec = "${lib.getExe launch} ${layout.backend} ${layout.profileName} ${name} %U";
    inherit (app) icon mimeTypes;
    terminal = false;
  }) profile.apps;
  manager = pkgs.callPackage ../../pkg/nslaunch/manager {
    nsmaint = maintain;
    nslaunch = launch;
  };
  slots = lib.mapAttrsToList (_: profile: profile.slot) profiles;
  dynamicSlots = lib.range dynamicCfg.slotRange.min dynamicCfg.slotRange.max;
  mergeEntries = select: lib.mkMerge (map ({ backend, ... }: select backend) entries);
  appSubmodule = types.submodule {
    options = {
      package = mkOption {
        type = types.package;
        description = "Application package; its main program is launched in the sandbox.";
      };
      name = mkOption {
        type = types.nonEmptyStr;
        description = "Application name shown in the desktop launcher.";
      };
      icon = mkOption {
        type = types.nonEmptyStr;
        description = "Desktop icon name or absolute icon path.";
      };
      permissions = desktopPermissions;
      mounts.readOnly = mkOption {
        type = mountList;
        default = [ ];
        description = "Read-only mounts granted only to this application in the profile.";
      };
      browserSignIn = mkOption {
        type = types.nullOr (types.enum [ "slack" "zoom" ]);
        default = null;
        description = "Route sign-in HTTPS links for this app to an available browser in the same profile and return app scheme callbacks.";
      };
      gnomeAppearance = lib.mkEnableOption "GNOME title-bar layout and the dark GTK variant for this application";
      gnomeRestoreIcon = mkOption {
        type = types.bool;
        default = true;
        description = "Show this application’s icon in the GNOME panel while it is running.";
      };
      gnomeShowIconWhileVisible = mkOption {
        type = types.bool;
        default = true;
        description = "Keep the GNOME panel icon visible even when the application has an unminimized window.";
      };
      gnomeReopenHidden = lib.mkEnableOption "reopening a running instance without a window by launching it again from GNOME";
      autostart = {
        enable = lib.mkEnableOption "starting this application automatically on desktop login";
        startHidden = lib.mkEnableOption "starting this application hidden/minimized when autostarted";
      };
      startHiddenArgs = mkOption {
        type = types.listOf types.str;
        default = [ ];
        description = "Extra application arguments passed when launched with nslaunch --start-hidden.";
      };
      mimeTypes = mkOption {
        type = types.listOf types.nonEmptyStr;
        default = [ ];
        description = "Desktop MIME types and URI schemes this launcher handles.";
      };
      legacyConfigDir = mkOption {
        type = types.nullOr (types.strMatching "[A-Za-z0-9][A-Za-z0-9.-]*");
        default = null;
        description = "Chromium/Electron profile directory basename under XDG_CONFIG_HOME to copy with nsmaint migrate-app.";
      };
    };
  };
in
{
  options.smind.nslaunch.manager = {
    autostart = mkOption {
      type = types.bool;
      default = true;
      description = "Autostart Sandbox Manager hidden in the background on desktop login for instant opening.";
    };
  };

  options.smind.nslaunch.appCatalog = mkOption {
    default = { };
    description = "Curated sandbox-ready applications that dynamic sandboxes can enable (brave is always built in).";
    type = types.attrsOf appSubmodule;
  };

  options.smind.nslaunch.dynamic = {
    enable = lib.mkEnableOption "creating and destroying dynamic nslaunch sandboxes with independent VPN namespaces";
    users = mkOption {
      type = types.listOf types.str;
      default = [ ];
      description = "Normal desktop users authorized to create and manage dynamic sandboxes.";
    };
    slotRange = {
      min = mkOption {
        type = types.ints.between 1 63;
        default = 32;
        description = "Lowest slot number reserved for dynamic sandboxes.";
      };
      max = mkOption {
        type = types.ints.between 1 63;
        default = 63;
        description = "Highest slot number reserved for dynamic sandboxes.";
      };
    };
    maxSandboxesPerUser = mkOption {
      type = types.ints.between 1 32;
      default = 16;
      description = "Maximum number of concurrent dynamic sandboxes per authorized user.";
    };
    brave.package = lib.mkPackageOption pkgs "brave" { };
    brave.permissions = desktopPermissions;
    ts = mkOption {
      default = null;
      description = "Tailscale template for dynamic sandboxes; null disables dynamic Tailscale sandboxes.";
      type = types.nullOr (types.submodule {
        options = {
          authKeyFile = mkOption {
            type = types.nullOr (types.strMatching "/.*");
            default = null;
            description = "Optional runtime path to a reusable preauth key; when null or absent, sandboxes enroll interactively via the Manager UI.";
          };
          defaultExitNode = mkOption {
            type = types.nullOr types.nonEmptyStr;
            default = null;
            description = "Optional default Tailscale exit node name or address.";
          };
        };
      });
    };
    wg = mkOption {
      default = null;
      description = "WireGuard/NordVPN template for dynamic sandboxes; null disables dynamic WireGuard sandboxes.";
      type = types.nullOr (types.submodule {
        options = {
          privateKeyFile = mkOption {
            type = types.strMatching "/.*";
            description = "Absolute runtime private key file; never copied to the store.";
          };
          address = mkOption {
            type = types.nonEmptyStr;
            description = "IPv4 address of the WireGuard interface, including its prefix length.";
          };
          dns = mkOption {
            type = types.strMatching "[0-9.]+";
            description = "IPv4 DNS resolver reachable over the tunnel.";
          };
          peerPublicKey = mkOption {
            type = types.nonEmptyStr;
            description = "Base64 public key for the configured default peer.";
          };
          peerEndpoints = mkOption {
            type = types.nonEmptyListOf types.nonEmptyStr;
            description = "Default numeric IP:port endpoints sharing one peer key.";
          };
          nordvpn = mkOption {
            type = types.bool;
            default = true;
            description = "Enable NordVPN exit discovery for dynamic WireGuard sandboxes.";
          };
        };
      });
    };
    ssh = mkOption {
      default = null;
      description = "SSH SOCKS5 proxy tunnel template for dynamic sandboxes; null disables dynamic SSH sandboxes.";
      type = types.nullOr (types.submodule {
        options = {
          defaultDns = mkOption {
            type = types.strMatching "[0-9.]+";
            default = "1.1.1.1";
            description = "Default IPv4 DNS resolver queried over TCP through the SSH tunnel.";
          };
        };
      });
    };
  };

  options.smind.nslaunch.profiles = mkOption {
    default = { };
    description = "Named fail-closed network profiles with independent Tailscale, WireGuard or NetBird identities.";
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
        unconfined = lib.mkEnableOption "running applications with the host filesystem and only the profile’s network restrictions";
        shareDownloads = mkOption {
          type = types.bool;
          default = true;
          description = "Mount the profile user's ~/Downloads read-write at ~/Downloads inside isolated apps in this profile.";
        };
        mounts.readOnly = mkOption {
          type = mountList;
          default = [ ];
          description = "Read-only mounts shared with every isolated app in the profile.";
        };
        mounts.readWrite = mkOption {
          type = mountList;
          default = [ ];
          description = "Read-write mounts shared with every isolated app in the profile, subject to host permissions.";
        };
        trayColor = mkOption {
          type = types.nullOr (types.strMatching "#[0-9a-fA-F]{6}");
          default = null;
          description = "Optional #RRGGBB background for this profile’s GNOME panel app icons.";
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
        wg = mkOption {
          default = null;
          description = "WireGuard backend settings; null disables it for this profile.";
          type = types.nullOr (types.submodule {
            options = {
              privateKeyFile = mkOption {
                type = types.strMatching "/.*";
                description = "Absolute runtime private key file; never copied to the store.";
              };
              address = mkOption {
                type = types.nonEmptyStr;
                description = "IPv4 address of the WireGuard interface, including its prefix length.";
              };
              dns = mkOption {
                type = types.strMatching "[0-9.]+";
                description = "IPv4 DNS resolver reachable over the tunnel.";
              };
              peerPublicKey = mkOption {
                type = types.nonEmptyStr;
                description = "Base64 public key for the configured default peer.";
              };
              peerEndpoints = mkOption {
                type = types.nonEmptyListOf types.nonEmptyStr;
                description = "Default numeric IP:port endpoints sharing one peer key; one is selected at start or explicit reset.";
              };
              nordvpn = lib.mkEnableOption "NordVPN exit discovery for this WireGuard profile";
            };
          });
        };
        apps = mkOption {
          default = { };
          description = "Applications to run in the profile's network namespace, with generated desktop launchers.";
          type = types.attrsOf appSubmodule;
        };
        brave.package = lib.mkPackageOption pkgs "brave" { };
        brave.permissions = desktopPermissions;
        brave.autostart = {
          enable = lib.mkEnableOption "starting Brave automatically on desktop login";
          startHidden = lib.mkEnableOption "starting Brave hidden/minimized when autostarted";
        };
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

  config = lib.mkIf nslaunchEnabled {
    assertions = [ {
      assertion = lib.length slots == lib.length (lib.unique slots);
      message = "nslaunch profile slots must be unique on each host.";
    } {
      assertion = !dynamicCfg.enable || (
        dynamicCfg.users != [ ]
        && lib.all (u: config.users.users.${u}.isNormalUser or false) dynamicCfg.users
        && (dynamicCfg.ts != null || dynamicCfg.wg != null || dynamicCfg.ssh != null)
        && dynamicCfg.slotRange.min <= dynamicCfg.slotRange.max
        && lib.all (s: s < dynamicCfg.slotRange.min || s > dynamicCfg.slotRange.max) slots
      );
      message = "smind.nslaunch.dynamic requires at least one normal user, at least one backend (ts, wg or ssh), and a slotRange disjoint from declarative profile slots.";
    } {
      assertion = lib.all (app: app != "brave" && builtins.match "[a-z0-9][a-z0-9-]{0,23}" app != null) (lib.attrNames appCatalogCfg)
        && lib.all (app: appCatalogCfg.${app}.browserSignIn == null || app == appCatalogCfg.${app}.browserSignIn) (lib.attrNames appCatalogCfg);
      message = "smind.nslaunch.appCatalog entries need valid identifiers (not 'brave'); browserSignIn must match the app ('slack' or 'zoom').";
    } ] ++ lib.mapAttrsToList (name: profile: {
      assertion = builtins.match "[a-z0-9][a-z0-9-]{0,23}" name != null
        && (profile.ts != null || profile.nb != null || profile.wg != null)
        && (profile.wg == null || profile.slot != 0)
        && (config.users.users.${profile.user}.isNormalUser or false);
      message = "nslaunch profile ${name} needs a valid name, a normal user and at least one backend; WireGuard requires a nonzero slot.";
    }) profiles ++ lib.mapAttrsToList (name: profile: {
      assertion = lib.all (app: app != "brave" && builtins.match "[a-z0-9][a-z0-9-]{0,23}" app != null) (lib.attrNames profile.apps);
      message = "nslaunch profile ${name} has an invalid or reserved application identifier (brave is configured separately).";
    }) profiles ++ lib.mapAttrsToList (name: profile: {
      assertion = lib.all (app: profile.apps.${app}.browserSignIn == null || app == profile.apps.${app}.browserSignIn) (lib.attrNames profile.apps);
      message = "nslaunch profile ${name}: browserSignIn must match the app ('slack' or 'zoom').";
    }) profiles ++ lib.mapAttrsToList (name: profile: {
      assertion = !profile.unconfined || (profile.mounts.readOnly == [ ] && profile.mounts.readWrite == [ ]
        && lib.all (app: app.mounts.readOnly == [ ] && app.browserSignIn == null) (lib.attrValues profile.apps));
      message = "nslaunch profile ${name}: unconfined cannot be combined with profile or app mounts or the sandboxed browser sign-in broker.";
    }) profiles;
    programs.firejail.enable = true;
    security.wrappers.firejail.source = lib.mkForce (lib.getExe namespaceFirejail);
    security.wrappers.nslaunch-enter-netns = {
      source = "${enterNetns}/bin/nslaunch-enter-netns";
      owner = "root";
      group = "root";
      capabilities = "cap_sys_admin+ep";
    };
    environment.systemPackages = [ launch maintain manager ] ++ map desktopItem entries ++ lib.concatMap appDesktopItems entries;
    environment.etc = lib.mkMerge [
      (mergeEntries (backend: backend.namespaceConfig.environment.etc))
      (lib.mkIf config.smind.nslaunch.manager.autostart {
        "xdg/autostart/nslaunch-manager.desktop".text = ''
          [Desktop Entry]
          Type=Application
          Version=1.0
          Name=Sandbox Manager
          Comment=Keep Sandbox Manager ready in the background
          Exec=${lib.getExe manager} --hidden
          Icon=security-high-symbolic
          StartupNotify=false
          Terminal=false
        '';
      })
      {
        "xdg/autostart/nslaunch-autostart.desktop".text = ''
          [Desktop Entry]
          Type=Application
          Version=1.0
          Name=Sandbox Applications
          Comment=Start autostart-enabled nslaunch sandbox applications
          Exec=${lib.getExe maintain} autostart
          StartupNotify=false
          Terminal=false
        '';
      }
    ];
    networking = lib.mkMerge [
      (mergeEntries (backend: backend.namespaceConfig.networking))
      (lib.mkIf (dynamicCfg.enable && dynamicCfg.ts != null) {
        nat = {
          enable = true;
          internalIPs = map (slot: "10.206.0.${toString (slot * 4 + 2)}/32") dynamicSlots;
        };
        dhcpcd.denyInterfaces = [ "veth-ts-*" ];
        networkmanager.unmanaged = [ "interface-name:veth-ts-*" ];
      })
    ];
    services.netbird.clients = mergeEntries (backend: backend.config.services.netbird.clients or { });
    systemd.network.networks = lib.mkMerge [
      (mergeEntries (backend: backend.namespaceConfig.systemd.network.networks))
      (lib.mkIf (dynamicCfg.enable && dynamicCfg.ts != null) {
        "05-nslaunch-dynamic-unmanaged" = {
          matchConfig.Name = "veth-ts-*";
          linkConfig.Unmanaged = true;
        };
      })
    ];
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
      (lib.mkIf dynamicCfg.enable {
        nslaunch-dynamicd = {
          description = "Dynamic nslaunch sandbox network namespace and VPN manager";
          wantedBy = [ "multi-user.target" ];
          after = [ "network.target" "agenix.service" ];
          path = [ pkgs.iproute2 pkgs.nftables pkgs.wireguard-tools pkgs.curl pkgs.dnsutils pkgs.procps pkgs.systemd pkgs.tailscale ];
          environment = {
            PYTHONPATH = "${../../pkg/nordvpn-wireguard-extractor}";
            SSL_CERT_FILE = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";
          };
          serviceConfig = {
            Type = "notify";
            ExecStart = "${lib.getExe pkgs.python3} -s ${sandboxSources}/dynamicd.py serve ${dynamicdConfig}";
            StateDirectory = "nslaunch-dynamic";
            StateDirectoryMode = "0700";
            RuntimeDirectory = "nslaunch-dynamic";
            RuntimeDirectoryMode = "0755";
            RuntimeDirectoryPreserve = "yes";
            Restart = "on-failure";
            RestartSec = "2s";
          };
        };
      })
      (lib.mkIf (dynamicCfg.enable && dynamicCfg.ts != null) {
        "nslaunch-dyn-tailscaled@" = {
          description = "Dynamic Tailscale daemon for nslaunch sandbox %i";
          serviceConfig = {
            NetworkNamespacePath = "/run/netns/ts-%i";
            ExecStart = "${dynTailscaledRunner} %i";
            Restart = "on-failure";
            ProtectSystem = "strict";
            ProtectHome = true;
            PrivateTmp = true;
            ReadWritePaths = [ "/var/lib/nslaunch-dynamic" "/run/nslaunch-dynamic" ];
            TemporaryFileSystem = lib.optional config.services.resolved.enable "/run/systemd/resolve:ro";
            BindReadOnlyPaths = [
              "/run/nslaunch-dynamic/ts-%i/bootstrap-resolv.conf:/etc/resolv.conf"
              "/etc/netns/ts-%i/nsswitch.conf:/etc/nsswitch.conf"
            ];
            InaccessiblePaths = [ "-/run/nscd" "-/run/systemd/resolve/io.systemd.Resolve" "-/run/dbus" ];
          };
        };
      })
    ];
    systemd.user.services."nslaunch-ssh@" = lib.mkIf (dynamicCfg.enable && dynamicCfg.ssh != null) {
      description = "SSH proxy tunnel for dynamic nslaunch sandbox %i";
      after = [ "network-online.target" ];
      wantedBy = [ ];
      serviceConfig = {
        Type = "simple";
        ExecStart = "${lib.getExe pkgs.python3} -s ${sandboxSources}/ssh_tunnel.py run %i --socket ${dynamicSocketPath} --ssh ${lib.getExe' pkgs.openssh "ssh"} --tun2socks ${lib.getExe pkgs.tun2socks}";
        ExecReload = "${pkgs.coreutils}/bin/kill -HUP $MAINPID";
        Restart = "on-failure";
        RestartSec = "2s";
      };
    };
    systemd.sockets = mergeEntries (backend: backend.config.systemd.sockets or { });
    systemd.timers = mergeEntries (backend: backend.config.systemd.timers);
    system.build.nslaunch = launch;
    system.build.nsmaint = maintain;
    system.build.nslaunchManager = manager;
  };
}
