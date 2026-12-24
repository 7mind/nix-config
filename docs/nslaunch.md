# Namespace profiles

Declare named profiles with `smind.nslaunch.profiles` in a NixOS configuration built with nix-config. Each backend gets its own network namespace and VPN identity. An empty profile set installs nothing.

```nix
smind.nslaunch.profiles.work = {
  user = "desktop"; # An existing normal user
  slot = 1;
  trayColor = "#3584E4"; # Optional GNOME panel icon background
  ts = {
    authKeyFile = "/var/lib/tailscale-ns-work/authkey";
    exitNode = "work-exit";
  };
  # nb = { managementUrl = "https://netbird.example.org"; exitNetwork = "work-exit"; };
  # wg = { privateKeyFile = "/run/agenix/work-wireguard"; address = "10.5.0.2/32";
  #        dns = "194.242.2.4"; peerPublicKey = "<base64 peer key>";
  #        peerEndpoints = [ "192.0.2.1:51820" ]; nordvpn = true; };
  apps.slack = {
    package = pkgs.slack;
    name = "Slack";
    icon = "${pkgs.slack}/share/icons/hicolor/512x512/apps/slack.png";
    gnomeAppearance = true;
    gnomeReopenHidden = true;
  };
};
```

Use a unique slot `1`–`63` for each new profile. Slot `0` preserves the old VPN state directories, sockets, units and default node names. Browser data is migrated separately. Keep auth keys in runtime files, not Git or the Nix store. An optional `brave.certificateArchive` declares the runtime path and SHA-256 of a CA archive to import into that Brave profile only.

## Launch applications

Run `nslaunch [OPTIONS] ts|wg|nb PROFILE COMMAND [ARGS...]` as the profile's desktop user. Put `nslaunch` options before the backend; arguments after the command go to the app.

```bash
nslaunch ts work brave https://example.com/
nslaunch ts work slack
nslaunch ts work ssh user@tailnet-machine  # Network-only, using host SSH configuration
```

Brave and declared apps get generated desktop launchers and a private home at `$XDG_DATA_HOME/nslaunch/profiles/PROFILE/home` (`~/.local/share` by default). Apps in one profile **share that home and can read each other's data**. They start in a private filesystem and process/IPC namespaces, use the desktop's Wayland socket if present, and inherit the caller's standard input, output and error. The host home, X11, desktop D-Bus and host keyring are not shared. Devices and files outside the isolated home are opt-in. This is application isolation, not a VM boundary. Close apps before switching to another VPN backend or desktop runtime for a profile.

### Share files for one isolated launch

```bash
nslaunch --ro-mount "$HOME/reference" /mnt/reference \
         --rw-mount "$HOME/project/output" /mnt/output ts work brave
nslaunch --mount-cwd ts work brave
```

Repeat `--ro-mount SOURCE TARGET` or `--rw-mount SOURCE TARGET` to share multiple paths. Sources must be absolute. `--mount-cwd` mounts the current directory read-write at `/mnt/cwd` and starts the app there instead of in its sandbox home. These grants apply only to that launch of Brave or a declared app. They add to any profile mounts and cannot overlap them or each other. An app that reuses a running instance keeps that instance's existing mounts; quit it first to change them. Mount flags are rejected in network-only mode.

### Share files with every app in an isolated profile

```nix
smind.nslaunch.profiles.work.mounts = {
  readOnly = [ { source = "/home/desktop/reference"; target = "/mnt/reference"; } ];
  readWrite = [ { source = "/home/desktop/project"; target = "/mnt/project"; } ];
};
```

Sources must be existing regular files or directories, not symlinks. Destinations must be distinct, non-overlapping paths below `/mnt`. For a read-only mount that only one declared app needs, set `apps.<app>.mounts.readOnly` on the profile instead. Read-write grants respect the desktop user's host permissions. Grant only the files you intend to share, and avoid directories containing host service sockets. Restart the apps to apply mount changes.

All isolated profiles share the profile user's host `~/Downloads` read-write at `~/Downloads` inside the sandbox by default (`shareDownloads = true` on declarative profiles; enabled by default on dynamic sandboxes). Set `shareDownloads = false` on a declarative profile or toggle **Share `~/Downloads` (Read-Write)** off in Sandbox Manager to isolate a profile's Downloads directory. If the host `~/Downloads` directory does not exist, launch continues with a stderr notice.

### Use the host filesystem with a profile’s VPN

Run `nslaunch --unsandboxed ts work brave` to keep the profile's network namespace and DNS but use the host filesystem for this launch. Set `smind.nslaunch.profiles.work.unconfined = true` to make this the profile default. Both use the same network-only launcher as ordinary commands, including its protections against reuse of the host resolver and SSH ControlMaster. Use this mode only for trusted apps: they can read and write host files as the desktop user, and host services or existing host instances can act outside the namespace on their behalf.

Brave uses a separate data directory for each backend/profile pair under `$XDG_DATA_HOME/nslaunch/network-only` so it does not forward startup to the ordinary browser. Other apps use their normal host configuration. The mode does not move existing isolated data. Profile mounts, per-app device and Downloads grants, isolated GNOME settings, and the sandbox's browser sign-in broker are not applied. Profiles configured with `unconfined = true` cannot declare profile or app mounts or enable the sandboxed browser sign-in broker.

### Allow a device or override Downloads

Set `apps.<app>.permissions` (or `brave.permissions`) on the profile. Each grant is off by default:

- `audio = true` exposes just the session's PulseAudio socket. It works with PipeWire's PulseAudio compatibility service and permits playback, recording (including monitor sources), and session audio controls. Enable it only for apps trusted with session audio. It does not share `/dev/snd`, the session bus or the host runtime directory.
- `camera = true` exposes the accessible V4L2 capture devices found at launch. This works with direct capture devices such as USB webcams; it does not expose a PipeWire camera portal or promise support for cameras that require one. Restart the app after plugging in a camera.
- `downloads = "/home/desktop/Downloads/nslaunch"` (declarative profiles) overrides the profile default and mounts an existing desktop-owned directory read-write at `~/Downloads` for that app. It must not be a symlink or writable by other users. Existing files in the sandbox's own Downloads directory remain on disk but are hidden behind the mount.

### App sign-in (Slack and Zoom)

With `apps.slack.browserSignIn = "slack"` or `apps.zoom.browserSignIn = "zoom"`, the app’s sign-in buttons open its HTTPS sign-in link in an available browser in the same profile and VPN (preferring an already-running browser in that sandbox, otherwise launching Brave, Chromium, or Firefox). Returning from the browser sends `slack://` callbacks to Slack and `zoommtg://` / `zoomus://` callbacks to Zoom in the same sandbox. The link handler rejects unrelated URLs, `http://`, local files, and other schemes. It does not expose the host desktop bus or pass the login to the host browser. Fully quit the sandboxed apps after enabling the option so older instances do not receive links without the handler.

### Try the portal experiments

Both switches are off by default. Put either or both before the backend. Fully quit the app **and** the profile browser before switching URL modes; relaunching into a running instance does not change its sandbox.

```bash
nslaunch wg work zoom                         # existing URL and file policy
nslaunch --portal-urls wg work zoom           # same routes through the private OpenURI portal
nslaunch --portal-files wg work firefox       # FileChooser.OpenFile, if the app uses the portal
nslaunch --portal-urls --portal-files wg work zoom
```

`--portal-urls` changes the browser-opening transport, not the destinations. Both `xdg-open` and direct `OpenURI` requests use the same allowlisted router. The browser and the callback app are launched in the originating profile and VPN; arbitrary links are denied rather than sent to the host browser. Use it on apps and browsers that have declared sign-in routes.

`--portal-files` gives a portal-aware app read-only snapshots of regular files selected in the desktop file chooser. It refuses paths containing symlinks and caps copied data at 64 MiB per launch. Edits to the originals are not reflected in the snapshots. This does not allow save/export, folder selection, or drag-and-drop. For a test with no Downloads grant, use a profile with **Share Downloads** off and no app-level Downloads override. Portal support varies by app; a file dialog drawn by an app itself does not have host access. The launcher stages copies in its private runtime directory and removes them on normal teardown. File selection requires the normal desktop bus at `$XDG_RUNTIME_DIR/bus`. Missing portal services, failed setup, or a mount overlapping private portal state refuse the experimental launch. Neither switch exposes the host session bus. Both require filesystem isolation.

### Desktop settings

Brave and apps with `gnomeAppearance = true` read GNOME's title-bar layout at startup, including button order and side. They use Adwaita's dark GTK variant when GNOME prefers dark. The launcher does not share the host settings database or track live changes.

An unregistered command uses only the VPN namespace and retains the caller's working directory, PATH and home; use this for trusted tools only. An SSH shim prevents reuse of a host-network ControlMaster. An unavailable VPN daemon prevents launch. A disconnected VPN does not fall back to the physical uplink.

### Move an existing Brave profile

On the desktop where the original profile lives, quit old Brave and stop launching it from the old configuration. Then run `nsmaint migrate-brave PROFILE` **without sudo**. It copies into the new home without replacing an existing destination or removing the original. Launch with the new launcher and check bookmarks, settings and logins before treating the copy as authoritative. Saved passwords and cookies encrypted through the host keyring may not work in the new sandbox; the old profile stays available for rollback. Ordinary Brave is not touched.

For an Electron app declared with `legacyConfigDir` (for example `"Slack"`), quit the old app and run `nsmaint migrate-app PROFILE APP` as the desktop user. The same offline copy rules apply. This imports `$XDG_CONFIG_HOME/<legacyConfigDir>` (`~/.config` by default) into the sandbox's `.config` directory. When legacy data exists, the launcher refuses to start the app against an empty sandbox profile until the copy is done.

## Maintain the VPN

```bash
sudo nsmaint ts work status
sudo nsmaint ts work login
sudo nsmaint ts work enroll       # Uses the declared runtime auth-key file
sudo nsmaint ts work apply-exit  # Reapply the configured exit
```

Use `sudo nsmaint nb PROFILE status|login|apply-exit` for NetBird. Open interactive sign-in links in the ordinary browser. NetBird relays the callback from host loopback and permits one login at a time on port 53000.

`nsmaint` targets the profile's daemon socket. In contrast, the network-only command `nslaunch ts work tailscale status` uses the Tailscale CLI's default socket and can query the host daemon. The configured exit is applied when no exit is selected; an enrolled profile's runtime selection persists until replaced, or until an administrator runs `apply-exit` to restore the declared default. The namespaced daemon may report a read-only DNS warning; applications use its Quad100 resolver instead.

GNOME shows Brave and configured apps in the top panel while they run. When one app is shown for a sandbox, its panel icon uses the app's icon inside the sandbox's coloured circle: left-click to bring the app's window forward, minimize it if it's already in front, or restore it if it's minimized; right-click to open a context menu displaying the app name, sandbox name, and VPN backend, with **Show** (or **Reopen**), **Hide**, **Manage "<sandbox>"…**, and **Quit**. When more than one app is shown in the same sandbox, those icons merge into a single coloured sandbox icon with a running-app count; clicking it opens a menu listing each running app (click a row to focus/minimize/restore, or use its inline Hide and Quit buttons) along with **Hide All**, **Manage "<sandbox>"…**, and **Quit All**, and it unmerges back to a single app icon when only one remains. An app with no window stays listed; clicking its icon reopens it only if `gnomeReopenHidden = true`. Enable that only for apps like Slack that reopen their running instance on repeat launch. App icons disappear when the apps quit. Set `trayColor = "#RRGGBB"` on a profile (or choose a colour in the Sandbox Manager for dynamic sandboxes) to add coloured backgrounds. For a declared app, set `gnomeRestoreIcon = false` to hide its panel icon, or `gnomeShowIconWhileVisible = false` to hide it while it has only unminimized windows.

Click **Quick Settings → Sandboxes** to open or focus the standalone GTK4/Libadwaita **Sandboxes** manager (`nslaunch-manager`), or click its chevron arrow for a compact quick-launch menu listing running and stopped apps alongside **Open Sandbox Manager…** and **New Dynamic Sandbox…**. Inside the Sandbox Manager, monitor all declarative and dynamic sandboxes, launch or stop applications, control Tailscale (connect, reconnect, disconnect, interactive sign-in for dynamic sandboxes, searchable exit-node picker) and NordVPN WireGuard exits (searchable country picker + **Find Working Exit**), and create, configure, or destroy dynamic sandboxes.

With the GNOME extension active, the Manager remembers its window size and position. On reopening, it fits the window within the saved display’s usable area. If that display is gone, it centers the window on the display GNOME chooses and shrinks it as needed. Without the extension, window placement is left to the compositor.

By default (`smind.nslaunch.manager.autostart = true`), `nslaunch-manager --hidden` starts resident in the background on desktop login so clicking **Quick Settings → Sandboxes** opens immediately; closing the window hides it without tearing down the process (`nslaunch-manager --quit` stops it). A companion login autostart entry runs `nsmaint autostart` for the signed-in user, launching every declarative or dynamic app configured with `autostart = { enable = true; startHidden = ...; }` (or toggled in Sandbox Manager). Passing `--start-hidden` to `nslaunch` appends any configured `startHiddenArgs` (such as Slack’s `-u`) and tells the GNOME extension to minimize the app’s initial mapped window once while keeping its coloured panel icon ready to click.

## Dynamic sandboxes

Enable `smind.nslaunch.dynamic` and populate `smind.nslaunch.appCatalog` to let authorized desktop users create and destroy sandboxes dynamically without editing NixOS configuration:

```nix
smind.nslaunch.appCatalog.ghostty = {
  package = pkgs.ghostty;
  name = "Ghostty";
  icon = "com.mitchellh.ghostty";
};
smind.nslaunch.dynamic = {
  enable = true;
  users = [ "desktop" ];
  ts = { defaultExitNode = "work-exit"; }; # optional authKeyFile; otherwise sign in interactively in the UI
  wg = {
    privateKeyFile = "/run/agenix/nord-wireguard";
    address = "10.5.0.2/32";
    dns = "103.86.96.100";
    peerPublicKey = "<base64 peer key>";
    peerEndpoints = [ "192.0.2.1:51820" ];
    nordvpn = true;
  };
  ssh = { defaultDns = "1.1.1.1"; }; # Optional SSH SOCKS5 proxy backend (no remote software required)
};
```

Each dynamic sandbox receives its own network namespace, slot (default range `32`–`63`), and independent VPN or SSH tunnel (`tailscaled` via `nslaunch-dyn-tailscaled@<name>.service`, WireGuard via `nslaunch-dynamicd.service`, or an OpenSSH + `tun2socks` + TCP-over-SOCKS5 DNS bridge via user unit `nslaunch-ssh@<name>.service`). For SSH sandboxes, `nslaunch-dynamicd` creates the fail-closed `ssh-<name>` namespace and `ssh-<slot>` TUN interface (rejecting non-DNS UDP with ICMP `admin-prohibited` so browsers fall back from QUIC to TCP immediately) and passes the TUN and `127.0.0.53:53` DNS file descriptors to the unprivileged user service via `SCM_RIGHTS`, so `~/.ssh/config`, `ssh-agent`, and keys never touch root and no software is required on the remote SSH server. Root-owned network state persists in `/var/lib/nslaunch-dynamic/sandboxes.json` and is restored on boot; user-owned presentation and app settings (colour, SSH host/DNS, enabled catalog apps, per-app permissions) live in `$XDG_CONFIG_HOME/nslaunch/sandboxes.json`, and generated `.desktop` launchers are synced to `$XDG_DATA_HOME/applications/`. Declarative NixOS profiles remain marked as static and cannot be destroyed from the desktop UI. Destroying a dynamic sandbox stops its running apps, tears down its network namespace and tunnel (calling `tailscale logout` for Tailscale or stopping `nslaunch-ssh@<name>.service` for SSH), removes its `.desktop` files, and optionally deletes `$XDG_DATA_HOME/nslaunch/profiles/<name>` when requested.

```bash
nsmaint dynamic list
nsmaint dynamic create --name research --backend wg --color '#9141AC' --apps-json '{"brave":{"enabled":true}}'
nsmaint dynamic create --name jump --backend ssh --ssh-host my-vps --color '#E66100' --apps-json '{"brave":{"enabled":true}}'
nsmaint ssh jump desktop status|connect|disconnect|reconnect|set-host HOST [DNS]|inspect-host-key|trust-host-key
nsmaint dynamic update --name research --color '#3584E4'
nsmaint dynamic destroy --name research [--delete-data]
```

### WireGuard exits

```bash
sudo nsmaint wg work status
sudo nsmaint wg work exits nl
sudo nsmaint wg work select-exit nl HOSTNAME_FROM_LIST
sudo nsmaint wg work select-working-exit nl
sudo nsmaint wg work select-peer PUBLIC_KEY IP:PORT  # generic WireGuard
sudo nsmaint wg work apply-exit                     # restore a declared endpoint
```

`select-working-exit` looks for a working peer in the requested country. It keeps an already working peer in that country; otherwise it tests up to twelve candidates, three at a time, in temporary WireGuard namespaces without changing the app’s peer. It tests each endpoint and public key at most once, skips aliases of the active peer, and spreads early attempts across address prefixes. It uses the profile’s runtime key and resolver. A candidate must pass a WireGuard handshake, DNS-independent HTTPS, and a DNS query through the tunnel. It is checked again inside the app namespace before being saved; failed checks restore the previous peer. The command reports each failure and does not change the selection if this batch is exhausted. This is an explicit action, not periodic failover. A temporary probe can interfere with another machine using the same client key against the same server.

WireGuard profiles use slots `1`–`63`, with IPv4 inside the tunnel. There is no direct uplink in the app namespace; the kernel's encrypted WireGuard transport runs in the host namespace. DNS goes through the tunnel. When `nordvpn = true`, discovery queries NordVPN's public catalogue by country from the host, without an access token or the private key. Use NordVPN's two-letter country codes (e.g. `nl`, `gb`).

Selection changes the live peer without restarting apps or replacing their network namespace. A successful command means that the kernel accepted the new peer, not that the exit works. Use `status` for the latest handshake timestamp and verify traffic through the selected exit. Existing connections may break when the public IP changes. A runtime selection survives service and host restarts; `apply-exit` clears it and selects one of the declared endpoints. If the provider API is unavailable, the running peer and the configured defaults remain usable. Avoid using the same client key against the same server from multiple active machines: one connection can displace the other. For a NordVPN-enabled profile, open GNOME **Quick Settings → Sandboxes → Choose NordVPN exit**, select a flag (or filter by country name or code), and click **Find working exit**. This runs the same bounded search as `select-working-exit`: it keeps a working exit in that country or saves a verified replacement. If no candidate passes, it leaves the previous selection unchanged. Connections can drop while verifying a replacement. These controls belong to the profile owner and never change the host VPN. The administrator’s `nsmaint … select-exit` command still configures a named peer without a reachability check.

On the NetBird management side, distribute only the intended exit network and routing peer to each dedicated identity. The local reconciler excludes these exit networks from ordinary clients; it cannot pin a routing peer against management changes.
