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
};
```

Use a unique slot `1`–`63` for each new profile. Slot `0` is for migrating the old isolated Brave layout without changing its state directories, sockets, units, default node names, or browser data directory. Keep auth keys in runtime files, not Git or the Nix store. An optional `brave.certificateArchive` declares the runtime path and SHA-256 of a CA archive to import into that Brave profile only.

## Launch applications

Run `nslaunch ts|nb PROFILE COMMAND [ARGS...]` as the profile's desktop user:

```bash
nslaunch ts work ssh user@tailnet-machine
nslaunch ts work brave https://example.com/
nslaunch ts work bash
```

The command keeps the caller's working directory and PATH, with an SSH shim that prevents reuse of a host-network ControlMaster. An unavailable daemon prevents launch, and a disconnected VPN does not fall back to the physical uplink. `mosh` and `tssh` still need working UDP to their destination.

Use the `brave` entry point to select the isolated browser profile. A profile that enables both backends shares a Brave data directory between them: close the browser before switching backends. Launching a process in a namespace does not change the route of any existing external application or Unix-socket service it talks to.

## Maintain the VPN

```bash
sudo nsmaint ts work status
sudo nsmaint ts work login
sudo nsmaint ts work enroll       # Uses the declared runtime auth-key file
sudo nsmaint ts work apply-exit  # Reapply the configured exit
```

Use `sudo nsmaint nb PROFILE status|login|apply-exit` for NetBird. Open interactive sign-in links in the ordinary browser. NetBird relays the callback from host loopback and permits one login at a time on port 53000.

`nsmaint` targets the profile's daemon socket. In contrast, `nslaunch ts work tailscale status` uses the Tailscale CLI's default socket and can query the host daemon. The Tailscale exit node is reconciled from configuration, so a manual change can be overwritten by the timer. The namespaced daemon may report a read-only DNS warning because it cannot write the host resolver; applications use its Quad100 resolver instead.

On the NetBird management side, distribute only the intended exit network and routing peer to each dedicated identity. The local reconciler excludes these exit networks from ordinary clients; it cannot pin a routing peer against management changes.
