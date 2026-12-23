{ pkgs, layout, daemon, bootstrapName, resolver, bootstrapResolver, transportMark }:

let
  inherit (pkgs) lib;
  inherit (layout) namespace namespaceService hostInterface tunnelInterface hostAddress namespaceAddress firewallTable;
  uplink = "uplink";
  macHash = builtins.hashString "sha256" "nslaunch-mac:${namespace}";
  namespaceMac = "02:${builtins.substring 0 2 macHash}:${builtins.substring 2 2 macHash}:${builtins.substring 4 2 macHash}:${builtins.substring 6 2 macHash}:${builtins.substring 8 2 macHash}";
in
{
  networking.nat = {
    enable = true;
    internalIPs = [ "${namespaceAddress}/32" ];
  };
  networking.dhcpcd.denyInterfaces = [ hostInterface ];
  networking.networkmanager.unmanaged = [ "interface-name:${hostInterface}" ];
  systemd.network.networks."05-${namespace}-unmanaged" = {
    matchConfig.Name = hostInterface;
    linkConfig.Unmanaged = true;
  };

  environment.etc = (import ./nslaunch-resolver.nix { inherit namespace resolver; }) // {
    "${bootstrapName}/bootstrap-resolv.conf".text = ''
      nameserver ${bootstrapResolver}
      options use-vc timeout:2 attempts:2
    '';
  };

  systemd.services.${namespaceService} = {
    description = "Fail-closed network namespace ${namespace}";
    wantedBy = [ "multi-user.target" ];
    before = [ "${daemon}.service" ];
    path = [ pkgs.iproute2 pkgs.nftables pkgs.procps ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    script = ''
      set -euo pipefail
      ip link del ${hostInterface} 2>/dev/null || true
      ip netns del ${namespace} 2>/dev/null || true
      ip netns add ${namespace}

      # Attach the uplink only after the guard is installed. There is no
      # loopback or established-flow exception for application traffic.
      ip netns exec ${namespace} nft -f - <<'NFT'
      table inet ${firewallTable} {
        chain output {
          type filter hook output priority 100; policy drop;
          meta skuid 0 accept
          ${lib.optionalString (transportMark != null) "meta mark ${transportMark} counter accept"}
          oifname "${tunnelInterface}" counter accept
          counter reject with icmpx type admin-prohibited
        }
        chain forward {
          type filter hook forward priority 100; policy drop;
        }
      }
      NFT

      ip link add ${hostInterface} type veth peer name ${uplink} address ${namespaceMac} netns ${namespace}
      ip addr add ${hostAddress}/30 dev ${hostInterface}
      ip link set ${hostInterface} up
      ip -n ${namespace} addr add ${namespaceAddress}/30 dev ${uplink}
      ip -n ${namespace} link set ${uplink} up
      ip -n ${namespace} link set lo up
      ip -n ${namespace} route add default via ${hostAddress}
      ${lib.optionalString (transportMark != null) ''
        # Root's bootstrap DNS must precede NetBird's exit rules (105/110).
        ip -n ${namespace} rule add priority 100 uidrange 0-0 to ${bootstrapResolver}/32 lookup main
      ''}
      ip netns exec ${namespace} sysctl -q -w net.ipv4.conf.all.rp_filter=2
    '';
    preStop = ''
      set -euo pipefail
      ip link del ${hostInterface} 2>/dev/null || true
      ip netns del ${namespace} 2>/dev/null || true
    '';
  };
}
