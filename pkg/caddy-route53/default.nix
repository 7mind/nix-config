{ caddy }:
caddy.withPlugins {
  plugins = [ "github.com/caddy-dns/route53@v1.6.3" ];
  # Hash covers the xcaddy buildenv + go-mod-vendor tree; regenerated after the
  # nixpkgs bump changed the Go/xcaddy toolchain (module inputs unchanged).
  hash = "sha256-3Y62ef07f3MjLjtdYSZqWCMNyPmOYeEW9tb9+PfrjVQ=";
}
