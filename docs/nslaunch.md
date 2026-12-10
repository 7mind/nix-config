# Namespace profiles

Declare named profiles with `smind.nslaunch.profiles` in a NixOS configuration built with nix-config. Each backend gets its own network namespace and VPN identity. An empty profile set installs nothing.

```nix
smind.nslaunch.profiles.work = {
  user = "desktop"; # An existing normal user
  slot = 1;
  ts = {
    authKeyFile = "/var/lib/tailscale-ns-work/authkey";
    exitNode = "work-exit";
  };
  # nb = { managementUrl = "https://netbird.example.org"; exitNetwork = "work-exit"; };
  apps.slack = {
    package = pkgs.slack;
    name = "Slack";
    icon = "${pkgs.slack}/share/icons/hicolor/512x512/apps/slack.png";
  };
};
```

Use a unique slot `1`–`63` for each new profile. Slot `0` preserves the old VPN state directories, sockets, units and default node names. Browser data is migrated separately. Keep auth keys in runtime files, not Git or the Nix store. An optional `brave.certificateArchive` declares the runtime path and SHA-256 of a CA archive to import into that Brave profile only.

## Launch applications

Run `nslaunch ts|nb PROFILE COMMAND [ARGS...]` as the profile's desktop user:

```bash
nslaunch ts work brave https://example.com/
nslaunch ts work slack
nslaunch ts work ssh user@tailnet-machine  # Network-only, using host SSH configuration
```

Brave and declared apps get generated desktop launchers and a private home at `$XDG_DATA_HOME/nslaunch/profiles/PROFILE/home` (`~/.local/share` by default). Apps in one profile **share that home and can read each other's data**. They start in a private filesystem and process/IPC namespaces, use the desktop's Wayland socket if present, and inherit the caller's standard input, output and error. The host home, X11, desktop D-Bus, host keyring and audio sockets are not shared. This is application isolation, not a VM boundary. Close apps before switching to another VPN backend or desktop runtime for a profile.

When GNOME prefers dark, each new Brave instance gets Adwaita's dark GTK variant. The launcher does not share the settings database or track live changes.

An unregistered command uses only the VPN namespace and retains the caller's working directory, PATH and home; use this for trusted tools only. An SSH shim prevents reuse of a host-network ControlMaster. An unavailable VPN daemon prevents launch. A disconnected VPN does not fall back to the physical uplink.

### Move an existing Brave profile

On the desktop where the original profile lives, quit old Brave and stop launching it from the old configuration. Then run `nsmaint migrate-brave PROFILE` **without sudo**. It copies into the new home without replacing an existing destination or removing the original. Launch with the new launcher and check bookmarks, settings and logins before treating the copy as authoritative. Saved passwords and cookies encrypted through the host keyring may not work in the new sandbox; the old profile stays available for rollback. Ordinary Brave is not touched.

## Maintain the VPN

```bash
sudo nsmaint ts work status
sudo nsmaint ts work login
sudo nsmaint ts work enroll       # Uses the declared runtime auth-key file
sudo nsmaint ts work apply-exit  # Reapply the configured exit
```

Use `sudo nsmaint nb PROFILE status|login|apply-exit` for NetBird. Open interactive sign-in links in the ordinary browser. NetBird relays the callback from host loopback and permits one login at a time on port 53000.

`nsmaint` targets the profile's daemon socket. In contrast, the network-only command `nslaunch ts work tailscale status` uses the Tailscale CLI's default socket and can query the host daemon. The configured exit is applied when no exit is selected; an enrolled profile's runtime selection persists until replaced, or until an administrator runs `apply-exit` to restore the declared default. The namespaced daemon may report a read-only DNS warning; applications use its Quad100 resolver instead.

In GNOME, open **Quick Settings → Sandboxes** to see running apps and control each profile's Tailscale connection. A disconnect keeps the apps open and blocks their traffic rather than switching them to the host uplink. The menu never changes the host Tailscale client. First-time enrollment still uses `nsmaint … login` or `enroll`.

On the NetBird management side, distribute only the intended exit network and routing peer to each dedicated identity. The local reconciler excludes these exit networks from ordinary clients; it cannot pin a routing peer against management changes.
